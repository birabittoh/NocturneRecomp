#!/usr/bin/env python3
import hashlib
import os
import sys
import glob
import platform
import shutil
import subprocess
import tomllib


SHADER_DIR = "shaders"
SHADER_NAME = "crt.slang"


def detect_preset(build_type="release"):
    os_name = platform.system()
    arch = platform.machine().lower()

    if os_name == "Linux":
        os_id = "linux"
    elif os_name == "Windows":
        os_id = "win"
    elif os_name == "Darwin":
        os_id = "mac"
    else:
        raise RuntimeError(f"Unsupported OS: {os_name}")

    if arch in ("x86_64", "amd64"):
        arch_id = "amd64"
    elif arch in ("aarch64", "arm64"):
        arch_id = "arm64"
    else:
        raise RuntimeError(f"Unsupported architecture: {arch}")

    return f"{os_id}-{arch_id}-{build_type}"


def check_deps():
    missing = [dep for dep in ("cmake", "ninja") if shutil.which(dep) is None]
    if missing:
        print(f"error: missing required tool(s): {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def find_clangxx():
    # Versioned binaries (clang++-20, clang++-22, …) only exist on Linux.
    if platform.system() != "Windows":
        for version in range(30, 17, -1):
            if shutil.which(f"clang++-{version}"):
                return f"clang++-{version}"
    if shutil.which("clang++"):
        return "clang++"
    print("error: no clang++ compiler found in PATH", file=sys.stderr)
    sys.exit(1)


def run(args, check=True, **kwargs):
    print(f"+ {' '.join(str(a) for a in args)}")
    result = subprocess.run(args, **kwargs)
    if result.returncode != 0 and check:
        sys.exit(result.returncode)
    return result


def load_manifest(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def blank_manifest_sdk_version(manifest_path):
    with open(manifest_path, "r") as f:
        lines = f.readlines()
    with open(manifest_path, "w") as f:
        for line in lines:
            if line.startswith("sdk_version"):
                f.write('sdk_version = ""\n')
            else:
                f.write(line)


def compute_codegen_hash(manifest, manifest_path):
    """Hash every input that determines codegen output."""
    h = hashlib.sha256()

    # 1. XEX binary
    xex_path = manifest["entrypoint"]["file_path"]
    with open(xex_path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)

    # 2. Include files (e.g. config/nocturnerecomp_config.toml)
    for inc in manifest["entrypoint"].get("includes", []):
        with open(inc, "rb") as f:
            h.update(f.read())

    # 3. Manifest itself, with sdk_version normalized out (codegen re-stamps it,
    #    build.py blanks it again — either way the hash must be stable).
    with open(manifest_path, "r") as f:
        for line in f:
            if not line.startswith("sdk_version"):
                h.update(line.encode())

    # 4. SDK identity
    sdk_version_file = os.path.join(os.path.dirname(manifest_path), ".sdk-version")
    if os.path.exists(sdk_version_file):
        with open(sdk_version_file, "rb") as f:
            h.update(f.read())

    return h.hexdigest()


# macOS has no Vulkan of its own, so the SDK's CMake stages a loader, MoltenVK
# and the driver manifest into <build dir>/vulkan (rexglue_helpers.cmake). The
# manifest is the only way the loader finds a driver.
VULKAN_RUNTIME_DIR = "vulkan"
ANDROID_JNI_DIR = os.path.join("android", "app", "jniLibs", "arm64-v8a")


def lib_extension():
    if platform.system() == "Windows":
        return ".dll"
    if platform.system() == "Darwin":
        return ".dylib"
    return ".so"


def copy_runtime_libs(is_windows, sdk_dir, build_type):
    # The SDK ships all build variants of each shared lib side by side
    # (e.g. rexruntime.dll, rexruntimed.dll, rexruntimerd.dll for release,
    # debug, and relwithdebinfo respectively) — only copy the one matching
    # the variant we just built, identified by its filename suffix.
    variant_suffix = {"release": "", "debug": "d", "relwithdebinfo": "rd"}[build_type]

    src_dir = os.path.join(sdk_dir, "bin" if is_windows else "lib")
    ext = lib_extension()

    if not os.path.isdir(src_dir):
        return
    for name in os.listdir(src_dir):
        if not name.endswith(ext):
            continue
        # GPU plugins are never loaded: the native renderer is the only one.
        if name.startswith(("rexgpu-", "librexgpu-")):
            continue
        stem = name[: -len(ext)]
        stem_suffix = "rd" if stem.endswith("rd") else "d" if stem.endswith("d") else ""
        if stem_suffix != variant_suffix:
            continue
        src = os.path.join(src_dir, name)
        print(f"+ cp {src} {name}")
        shutil.copy2(src, name)


def ndk_dir():
    ndk = os.environ.get("ANDROID_NDK_HOME")
    if not ndk:
        print("error: --android needs ANDROID_NDK_HOME set to the Android NDK", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(os.path.join(ndk, "build", "cmake", "android.toolchain.cmake")):
        print(f"error: no Android NDK at '{ndk}'", file=sys.stderr)
        sys.exit(1)
    return ndk.replace("\\", "/")


def use_host_rexglue(rexglue, android_sdk_dir):
    """Ninja re-invokes codegen through the target SDK's rexglue, which is an
    arm64 binary, so put the host one in its place."""
    bin_dir = os.path.join(android_sdk_dir, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    # CMake looks for the extensionless name, while cmd.exe only resolves it
    # when the .exe is there too.
    for name in {"rexglue", os.path.basename(rexglue)}:
        dst = os.path.join(bin_dir, name)
        print(f"+ cp {rexglue} {dst}")
        shutil.copy2(rexglue, dst)


def host_sdk_env(sdk_dir):
    """Environment in which the copied host rexglue finds its runtime library."""
    env = os.environ.copy()
    dirs = [os.path.abspath(os.path.join(sdk_dir, d)) for d in ("bin", "lib")]
    var = "PATH" if platform.system() == "Windows" else "LD_LIBRARY_PATH"
    if env.get(var):
        dirs.append(env[var])
    env[var] = os.pathsep.join(dirs)
    return env


def stage_android_libs(build_dir):
    """Copy the built libraries where Gradle packages them from."""
    os.makedirs(ANDROID_JNI_DIR, exist_ok=True)
    # Release and RelWithDebInfo runtimes have different names, and the app
    # would load a leftover of the other one.
    for name in os.listdir(ANDROID_JNI_DIR):
        if name.startswith(("librexruntime", "libTracyClient")):
            os.remove(os.path.join(ANDROID_JNI_DIR, name))
    for name in sorted(os.listdir(build_dir)):
        if name.endswith(".so") and not name.startswith("librexgpu-"):
            src = os.path.join(build_dir, name)
            print(f"+ cp {src} {ANDROID_JNI_DIR}")
            shutil.copy2(src, ANDROID_JNI_DIR)


def copy_post_process_shader(dest_root):
    src = os.path.join("resources", "shaders", SHADER_NAME)
    dest_dir = os.path.join(dest_root, SHADER_DIR)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, SHADER_NAME)
    print(f"+ cp {src} {dest}")
    shutil.copy2(src, dest)


def do_package(name, project_name, is_windows):
    import zipfile
    import tarfile

    pkg_dir = "pkg"
    os.makedirs(pkg_dir, exist_ok=True)

    exe = f"{project_name}.exe" if is_windows else project_name
    lib_suffix = lib_extension()
    candidates = [exe] + sorted(f for f in os.listdir(".") if f.endswith(lib_suffix))
    for src in candidates:
        if os.path.isfile(src):
            print(f"+ cp {src} {pkg_dir}/")
            shutil.copy2(src, pkg_dir)

    if os.path.isdir(VULKAN_RUNTIME_DIR):
        print(f"+ cp -r {VULKAN_RUNTIME_DIR} {pkg_dir}/")
        shutil.copytree(VULKAN_RUNTIME_DIR, os.path.join(pkg_dir, VULKAN_RUNTIME_DIR),
                        dirs_exist_ok=True)

    copy_post_process_shader(pkg_dir)

    root_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    readme_src = os.path.join(root_dir, "README.md")
    print(f"+ cp {readme_src} {pkg_dir}/")
    shutil.copy2(readme_src, pkg_dir)

    os.makedirs(os.path.join(pkg_dir, "game"), exist_ok=True)

    if is_windows:
        archive_path = f"{name}.zip"
        print(f"+ zip {archive_path}")
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirnames, filenames in os.walk(pkg_dir):
                if not filenames and not dirnames:
                    arcname = os.path.relpath(dirpath, pkg_dir) + "/"
                    zf.writestr(arcname, "")
                for f in sorted(filenames):
                    src = os.path.join(dirpath, f)
                    arcname = os.path.relpath(src, pkg_dir)
                    zf.write(src, arcname)
    else:
        archive_path = f"{name}.tar.gz"
        print(f"+ tar {archive_path}")
        with tarfile.open(archive_path, "w:gz") as tf:
            for f in sorted(os.listdir(pkg_dir)):
                tf.add(os.path.join(pkg_dir, f), arcname=f)

    github_env = os.environ.get("GITHUB_ENV")
    if github_env:
        with open(github_env, "a") as fh:
            fh.write(f"ARTIFACT_PATH={archive_path}\n")
            fh.write(f"ARTIFACT_NAME={name}\n")


def parse_args():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--sdk-dir", default="sdk", help="Path to the ReXGlue SDK (default: sdk)")
    p.add_argument("--package", metavar="NAME", help="Package built output into NAME.zip (Windows) or NAME.tar.gz (Linux); skips the build")
    p.add_argument("--release", action="store_true", help="Build an optimized release without debug symbols (uses the release CMake preset); default is RelWithDebInfo")
    p.add_argument("--android", action="store_true", help=f"Cross-compile for Android (arm64) and stage the libraries into {ANDROID_JNI_DIR} for Gradle; needs ANDROID_NDK_HOME")
    p.add_argument("--android-sdk-dir", default=os.path.join("sdk", "android-arm64"), help="Path to the Android ReXGlue SDK, used with --android (default: sdk/android-arm64)")
    p.add_argument("--force-codegen", action="store_true", help="Force codegen even if inputs are unchanged")
    p.add_argument("--strict-codegen", action="store_true", help="Abort the build if codegen returns a non-zero exit code")
    return p.parse_args()


def main():
    args = parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    root = os.path.normpath(os.path.join(script_dir, ".."))
    os.chdir(root)

    is_windows = platform.system() == "Windows"

    manifests = glob.glob("*_manifest.toml")
    if len(manifests) != 1:
        print(
            f"error: expected exactly one *_manifest.toml in the repo root, "
            f"found: {manifests if manifests else 'none'}",
            file=sys.stderr,
        )
        sys.exit(1)
    manifest_path = manifests[0]
    manifest = load_manifest(manifest_path)
    project_name = manifest["project"]["name"]

    if args.package:
        do_package(args.package, project_name, is_windows)
        return

    ndk = ndk_dir() if args.android else None

    sdk_dir = args.sdk_dir
    rexglue = os.path.join(sdk_dir, "bin", "rexglue.exe" if is_windows else "rexglue")

    if not os.path.exists(rexglue):
        print(f"SDK not found at '{sdk_dir}' — downloading pinned version...")
        run([sys.executable, os.path.join(script_dir, "download-sdk.py"), os.path.abspath(sdk_dir), "--pinned"])

    android_sdk_dir = os.path.abspath(args.android_sdk_dir).replace("\\", "/")
    if args.android and not os.path.isdir(os.path.join(android_sdk_dir, "lib")):
        print(f"Android SDK not found at '{android_sdk_dir}', downloading pinned version...")
        run([sys.executable, os.path.join(script_dir, "download-sdk.py"), android_sdk_dir,
             "--pinned", "--platform", "android-arm64"])

    xex_path = manifest["entrypoint"]["file_path"]

    if not os.path.exists(xex_path):
        print(f"error: XEX not found at '{xex_path}' — place the game's default.xex there before building", file=sys.stderr)
        sys.exit(1)

    check_deps()

    build_type = "release" if args.release else "relwithdebinfo"
    preset = f"android-arm64-{build_type}" if args.android else detect_preset(build_type)
    exe_name = f"{project_name}.exe" if is_windows else project_name
    build_dir = os.path.join("out", "build", preset)
    build_output = os.path.join(build_dir, exe_name)

    cmake_configure_args = [f"-DPython3_EXECUTABLE={sys.executable}"]
    if args.android:
        cmake_configure_args += [
            f"-DCMAKE_ANDROID_NDK={ndk}",
            f"-DCMAKE_PREFIX_PATH={android_sdk_dir}",
            f"-DCMAKE_FIND_ROOT_PATH={android_sdk_dir}",
        ]
    else:
        cmake_configure_args += [
            f"-DCMAKE_PREFIX_PATH={sdk_dir}",
            f"-DCMAKE_CXX_COMPILER={find_clangxx()}",
        ]
    if shutil.which("sccache"):
        cmake_configure_args += [
            "-DCMAKE_CXX_COMPILER_LAUNCHER=sccache",
        ]

    stamp_path = os.path.join("out", "codegen.stamp")
    new_hash = compute_codegen_hash(load_manifest(manifest_path), manifest_path)
    generated_present = os.path.exists(os.path.join("generated", "sources.cmake"))
    old_hash = None
    if os.path.exists(stamp_path):
        with open(stamp_path, "r") as f:
            old_hash = f.read().strip()

    # codegen re-stamps sdk_version into the manifest it was given, and the
    # CMake build can run codegen again on its own; blank it back out in the
    # working tree once building is over, even when it failed.
    try:
        if not args.force_codegen and new_hash == old_hash and generated_present:
            print("+ codegen inputs unchanged — skipping codegen (incremental build)")
        else:
            run([rexglue, "codegen", manifest_path], check=args.strict_codegen)

            os.makedirs("out", exist_ok=True)
            with open(stamp_path, "w") as f:
                f.write(new_hash)

        build_env = None
        if args.android:
            use_host_rexglue(rexglue, android_sdk_dir)
            build_env = host_sdk_env(sdk_dir)

        run(["cmake", "--preset", preset] + cmake_configure_args)
        run(["cmake", "--build", "--preset", preset, "--parallel", str(os.cpu_count() or 1)], env=build_env)
    finally:
        blank_manifest_sdk_version(manifest_path)

    if args.android:
        stage_android_libs(build_dir)
        return  # the APK is Gradle's (android/)

    if not os.path.exists(build_output):
        print(f"error: build output not found at '{build_output}'", file=sys.stderr)
        sys.exit(1)

    lib_suffix = lib_extension()
    to_remove = [exe_name] + [f for f in os.listdir(".") if f.endswith(lib_suffix)]
    for name in to_remove:
        if os.path.isfile(name):
            print(f"+ rm {name}")
            os.remove(name)

    print(f"+ cp {build_output} {exe_name}")
    shutil.copy2(build_output, exe_name)

    staged_vulkan = os.path.join(build_dir, VULKAN_RUNTIME_DIR)
    if os.path.isdir(staged_vulkan):
        print(f"+ cp -r {staged_vulkan} {VULKAN_RUNTIME_DIR}")
        shutil.copytree(staged_vulkan, VULKAN_RUNTIME_DIR, dirs_exist_ok=True)

    copy_runtime_libs(is_windows, sdk_dir, build_type)


if __name__ == "__main__":
    main()
