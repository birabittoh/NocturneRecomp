// Discord Rich Presence through Discord's Social SDK, for Android, where
// there is no IPC socket: the SDK binds to the installed Discord app's RPC
// service. Rich presence without authentication: the application id and
// UpdateRichPresence, no Connect().
//
// The SDK's Java side needs the activity first (DiscordSocialSdkInit.
// setEngineActivity, from NocturneRecompActivity.onCreate). The Client is only
// touched from the worker thread, which also runs the SDK's callbacks.
#include "discord_social_sdk.h"

#if REX_PLATFORM_ANDROID && NOCTURNE_DISCORD_SOCIAL_SDK

#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdlib>
#include <mutex>
#include <string>
#include <thread>

#include <rex/cvar.h>
#include <rex/logging.h>

#define DISCORDPP_IMPLEMENTATION
#include "discordpp.h"

REXCVAR_DEFINE_BOOL(discord_activity, true, "Thirdparty", "Enable Discord Rich Presence activity");

namespace rex::discord_rpc {
namespace {

// The Social SDK shows "Game" unless the activity names itself.
constexpr char kGameName[] = "NocturneRecomp";

// Discord allows 5 activity updates per 20 seconds: one per 4 s at most, the
// latest wins. A refused update is tried again after kRetryInterval (the
// Discord app missing, signed out, not running yet).
constexpr auto kSendInterval = std::chrono::seconds(4);
constexpr auto kRetryInterval = std::chrono::seconds(15);
constexpr auto kPollInterval = std::chrono::milliseconds(250);

bool SamePresence(const Presence& a, const Presence& b) {
  return a.details_ == b.details_ && a.state_ == b.state_ &&
         a.large_image_key_ == b.large_image_key_ &&
         a.large_image_text_ == b.large_image_text_ &&
         a.small_image_key_ == b.small_image_key_ &&
         a.small_image_text_ == b.small_image_text_;
}

struct State {
  std::mutex mutex;
  std::condition_variable wake;
  std::thread thread;
  bool running = false;
  std::string client_id;
  Presence presence;
};

State& state() {
  static State s;
  return s;
}

discordpp::Activity BuildActivity(const Presence& p, uint64_t start_ms) {
  discordpp::Activity activity;
  activity.SetType(discordpp::ActivityTypes::Playing);
  activity.SetName(kGameName);
  if (!p.details_.empty())
    activity.SetDetails(p.details_);
  if (!p.state_.empty())
    activity.SetState(p.state_);
  discordpp::ActivityTimestamps timestamps;
  timestamps.SetStart(start_ms);
  activity.SetTimestamps(timestamps);
  if (!p.large_image_key_.empty() || !p.small_image_key_.empty()) {
    discordpp::ActivityAssets assets;
    if (!p.large_image_key_.empty()) {
      assets.SetLargeImage(p.large_image_key_);
      if (!p.large_image_text_.empty())
        assets.SetLargeText(p.large_image_text_);
    }
    if (!p.small_image_key_.empty()) {
      assets.SetSmallImage(p.small_image_key_);
      if (!p.small_image_text_.empty())
        assets.SetSmallText(p.small_image_text_);
    }
    activity.SetAssets(assets);
  }
  return activity;
}

void Worker() {
  State& s = state();
  using Clock = std::chrono::steady_clock;
  const uint64_t start_ms = static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count());
  uint64_t application_id = 0;
  {
    std::lock_guard<std::mutex> lock(s.mutex);
    application_id = std::strtoull(s.client_id.c_str(), nullptr, 10);
  }
  if (application_id == 0) {
    REXLOG_WARN("[discord] bad application id");
    return;
  }

  discordpp::Client client;
  // The SDK's own errors, each message once in a row.
  std::string last_log;
  client.AddLogCallback(
      [&last_log](std::string message, discordpp::LoggingSeverity) {
        if (message == last_log)
          return;
        last_log = message;
        REXLOG_WARN("[discord] sdk: {}", message);
      },
      discordpp::LoggingSeverity::Error);
  client.SetApplicationId(application_id);

  // What Discord shows, as far as the last answer told.
  bool shown_valid = false;
  bool shown_enabled = false;
  Presence shown;
  bool in_flight = false;
  bool ok_reported = false;
  std::string failure_reported;
  Clock::time_point next_send = Clock::now();

  std::unique_lock<std::mutex> lock(s.mutex);
  while (s.running) {
    const Presence wanted = s.presence;
    lock.unlock();
    const bool enabled = REXCVAR_GET(discord_activity);

    if (!in_flight && Clock::now() >= next_send &&
        (!shown_valid || enabled != shown_enabled ||
         (enabled && !SamePresence(wanted, shown)))) {
      next_send = Clock::now() + kSendInterval;
      if (!enabled) {
        client.ClearRichPresence();
        shown_valid = true;
        shown_enabled = false;
      } else {
        in_flight = true;
        client.UpdateRichPresence(
            BuildActivity(wanted, start_ms), [&, wanted](discordpp::ClientResult result) {
              in_flight = false;
              if (result.Successful()) {
                shown_valid = true;
                shown_enabled = true;
                shown = wanted;
                failure_reported.clear();
                if (!ok_reported)
                  REXLOG_INFO("[discord] connected");
                ok_reported = true;
                return;
              }
              // Discord missing or not signed in: try again later, saying so once.
              shown_valid = false;
              next_send = Clock::now() + kRetryInterval;
              const std::string error = result.Error();
              if (error != failure_reported) {
                REXLOG_INFO("[discord] activity not shown ({}); trying again every {}s", error,
                            static_cast<long long>(kRetryInterval.count()));
                failure_reported = error;
              }
              ok_reported = false;
            });
      }
    }
    discordpp::RunCallbacks();

    lock.lock();
    s.wake.wait_for(lock, kPollInterval, [&] { return !s.running; });
  }
  lock.unlock();

  client.ClearRichPresence();
  for (int i = 0; i < 4; ++i) {
    discordpp::RunCallbacks();
    std::this_thread::sleep_for(std::chrono::milliseconds(25));
  }
}

}  // namespace

void Start(const char* client_id, const Presence& initial) {
  if (!client_id || !*client_id)
    return;
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mutex);
  s.presence = initial;
  if (s.running || s.thread.joinable())
    return;
  s.client_id = client_id;
  s.running = true;
  s.thread = std::thread(Worker);
}

void SetPresence(const Presence& p) {
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mutex);
  s.presence = p;
}

void SetDetails(const std::string& details) {
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mutex);
  s.presence.details_ = details;
}

void SetState(const std::string& value) {
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mutex);
  s.presence.state_ = value;
}

void SetLargeImage(const std::string& key, const std::string& text) {
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mutex);
  s.presence.large_image_key_ = key;
  s.presence.large_image_text_ = text;
}

void SetSmallImage(const std::string& key, const std::string& text) {
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mutex);
  s.presence.small_image_key_ = key;
  s.presence.small_image_text_ = text;
}

void Stop() {
  State& s = state();
  {
    std::lock_guard<std::mutex> lock(s.mutex);
    s.running = false;
  }
  s.wake.notify_all();
  if (s.thread.joinable())
    s.thread.join();
}

}  // namespace rex::discord_rpc

#endif  // REX_PLATFORM_ANDROID && NOCTURNE_DISCORD_SOCIAL_SDK
