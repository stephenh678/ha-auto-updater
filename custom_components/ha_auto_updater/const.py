DOMAIN = "ha_auto_updater"
PLATFORMS = ["sensor", "binary_sensor", "switch", "button", "select", "number"]

# ---------------------------------------------------------------------------
# Config / options keys
# ---------------------------------------------------------------------------

# Schedule
CONF_ENABLED = "enabled"
CONF_FREQUENCY = "frequency"
CONF_TIME_OF_DAY = "time_of_day"
CONF_DAY_OF_WEEK = "day_of_week"

# Timing
CONF_PRE_NOTIFY_DELAY = "pre_notify_delay"   # minutes before installing
CONF_STAGGER_DELAY = "stagger_delay"          # seconds between each update
CONF_RETRY_DELAY = "retry_delay"             # seconds between install retry attempts

# Version filters
CONF_INCLUDE_MAJOR = "include_major"
CONF_SKIP_BETA = "skip_beta"

# Feature toggles (stored in options, exposed as switch entities)
CONF_BACKUP_BEFORE_UPDATE = "backup_before_update"
CONF_ABORT_ON_BACKUP_FAILURE = "abort_on_backup_failure"
CONF_BACKUP_CLEANUP = "backup_cleanup"          # auto-purge old pre-update backups
CONF_BACKUP_KEEP_DAYS = "backup_keep_days"      # purge pre-update backups older than N days
CONF_DEBUG = "debug_logging"
CONF_AUTO_RESTART = "auto_restart"
CONF_WEEKLY_DIGEST = "weekly_digest"
CONF_AUTO_QUARANTINE = "auto_quarantine"

# Category update toggles
CONF_UPDATE_ADDONS = "update_addons"
CONF_UPDATE_HACS = "update_hacs"
CONF_UPDATE_FIRMWARE = "update_firmware"
CONF_UPDATE_SYSTEM = "update_system"

# Notifications (switch entities)
CONF_NOTIFY_SUCCESS = "notify_success"
CONF_NOTIFY_FAILURE = "notify_failure"
CONF_NOTIFY_SERVICE = "notify_service"

# Notifications
CONF_NOTIFY_ON_NEW_UPDATES = "notify_on_new_updates"
DEFAULT_NOTIFY_ON_NEW_UPDATES = False

# Limits & Guards
CONF_MAX_UPDATES_PER_RUN = "max_updates_per_run"
CONF_MIN_DISK_SPACE_GB = "min_disk_space_gb"

# Exclusions
CONF_EXCLUDED_ENTITIES = "excluded_entities"

# ---------------------------------------------------------------------------
# Frequency options
# ---------------------------------------------------------------------------
FREQ_HOURLY = "hourly"
FREQ_DAILY = "daily"
FREQ_WEEKLY = "weekly"
FREQUENCY_OPTIONS = [FREQ_HOURLY, FREQ_DAILY, FREQ_WEEKLY]

# ---------------------------------------------------------------------------
# Day of week (Python weekday: Mon=0)
# ---------------------------------------------------------------------------
DAYS_OF_WEEK = {
    "Monday": 0,
    "Tuesday": 1,
    "Wednesday": 2,
    "Thursday": 3,
    "Friday": 4,
    "Saturday": 5,
    "Sunday": 6,
}

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
DEFAULT_ENABLED = True
DEFAULT_FREQUENCY = FREQ_DAILY
DEFAULT_TIME_OF_DAY = "02:00"
DEFAULT_DAY_OF_WEEK = "Monday"
DEFAULT_PRE_NOTIFY_DELAY = 5        # minutes
DEFAULT_STAGGER_DELAY = 30          # seconds
DEFAULT_RETRY_DELAY = 60             # seconds
DEFAULT_INCLUDE_MAJOR = False
DEFAULT_SKIP_BETA = True
DEFAULT_BACKUP_BEFORE_UPDATE = True
DEFAULT_ABORT_ON_BACKUP_FAILURE = False
DEFAULT_BACKUP_CLEANUP = False
DEFAULT_BACKUP_KEEP_DAYS = 7         # days
DEFAULT_DEBUG = False
DEFAULT_AUTO_RESTART = False
DEFAULT_WEEKLY_DIGEST = False
DEFAULT_NOTIFY_SUCCESS = True
DEFAULT_NOTIFY_FAILURE = True
DEFAULT_NOTIFY_SERVICE = ""
DEFAULT_MAX_UPDATES_PER_RUN = 0     # 0 = unlimited
DEFAULT_MIN_DISK_SPACE_GB = 1.5      # GB
DEFAULT_AUTO_QUARANTINE = True
DEFAULT_UPDATE_ADDONS = True
DEFAULT_UPDATE_HACS = True
DEFAULT_UPDATE_FIRMWARE = True
DEFAULT_UPDATE_SYSTEM = True
DEFAULT_EXCLUDED_ENTITIES: list = []

# ---------------------------------------------------------------------------
# Bus Events
# ---------------------------------------------------------------------------
EVENT_UPDATE_START = "ha_auto_updater_start"
EVENT_BACKUP_START = "ha_auto_updater_backup_start"
EVENT_BACKUP_COMPLETE = "ha_auto_updater_backup_complete"
EVENT_ITEM_COMPLETE = "ha_auto_updater_item_complete"
EVENT_RUN_FINISHED = "ha_auto_updater_finished"

# ---------------------------------------------------------------------------
# Service names
# ---------------------------------------------------------------------------
SERVICE_RUN_UPDATES = "run_updates"
SERVICE_INSTALL_SINGLE = "install_single"
SERVICE_SNOOZE_UPDATE = "snooze_update"
SERVICE_CLEAR_SNOOZE = "clear_snooze"
DEFAULT_SNOOZE_DAYS = 7

# ---------------------------------------------------------------------------
# Repeated-failure escalation
# ---------------------------------------------------------------------------
# If the same component fails on this many consecutive runs, escalate the
# failure notification so it can be dealt with manually.
FAILURE_ESCALATION_THRESHOLD = 3

# ---------------------------------------------------------------------------
# hass.data key
# ---------------------------------------------------------------------------
DATA_COORDINATOR = "coordinator"

# ---------------------------------------------------------------------------
# History / state persistence files
# ---------------------------------------------------------------------------
HISTORY_FILE = "ha_auto_updater_history.json"
MAX_HISTORY_ENTRIES = 50

# Digest state persistence file
DIGEST_STATE_FILE = "ha_auto_updater_digest.json"
# Tracks pre-update backups we created, for auto-cleanup
BACKUP_STATE_FILE = "ha_auto_updater_backups.json"
# Tracks per-entity snooze expiry timestamps
SNOOZE_STATE_FILE = "ha_auto_updater_snooze.json"
# Tracks the run currently in progress so an interrupted run (HA restarted by
# a Core/OS update, crash, integration reload) can be reconstructed on startup
RUN_STATE_FILE = "ha_auto_updater_run.json"

# ---------------------------------------------------------------------------
# System-update handling
# ---------------------------------------------------------------------------
# Seconds to watch a non-blocking Core/OS/Supervisor install before deciding
# whether it started, finished, or was rejected.
SYSTEM_UPDATE_WATCH_SECONDS = 180
SYSTEM_UPDATE_POLL_SECONDS = 5
# Seconds to wait for an install to finish when its service call timed out or
# failed but the entity still reports it in progress, before trying again.
INSTALL_SETTLE_SECONDS = 1800
# Seconds after a manual system-update trigger during which the scan that runs
# straight afterwards won't call it failed just because nothing is in progress yet.
VERIFY_GRACE_SECONDS = 600
# Days to keep looking for a pre-update backup that finished after the wait gave up.
UNRECORDED_BACKUP_DAYS = 2
# Minutes after startup to run a follow-up pass when the previous run was cut
# short by a system update restart and still had updates queued.
RESUME_RUN_DELAY_MINUTES = 10
# Seconds to wait after an update entity changes before rescanning, so the
# burst of state writes that follows a restart or a reload costs one scan.
UPDATE_SCAN_DEBOUNCE_SECONDS = 2
# The domain update entities live in.
UPDATE_DOMAIN = "update"

# Seconds to allow a pre-update backup to complete
BACKUP_TIMEOUT_SECONDS = 1800

# Update entity device_class value that identifies firmware updates
FIRMWARE_DEVICE_CLASS = "firmware"
# Platforms that expose device firmware updates without always setting
# device_class (kept as a fallback for the Firmware category)
FIRMWARE_PLATFORMS = {
    "esphome", "zwave_js", "matter", "bluetooth", "shelly", "tasmota", "wled",
    "unifi", "unifiprotect", "zha", "tuya", "homewizard", "roborock", "reolink",
    "ring", "fritz", "tplink", "synology_dsm", "nanoleaf", "wiz", "yeelight",
    "devolo_home_network", "sonos", "philips_js", "lametric", "ruckus_unleashed",
    "airgradient", "dormakaba_dkey", "nut", "fronius", "enphase_envoy",
}

# ---------------------------------------------------------------------------
# 1.4.0 features
# ---------------------------------------------------------------------------
# Release cooldown: only install a version once it has been available this long
CONF_MIN_RELEASE_AGE_DAYS = "min_release_age_days"
DEFAULT_MIN_RELEASE_AGE_DAYS = 0          # 0 = install as soon as a version appears
MAX_RELEASE_AGE_DAYS = 60

# Automatic (scheduled / follow-up) runs are skipped while any of these is on
CONF_BLOCKING_ENTITIES = "blocking_entities"
DEFAULT_BLOCKING_ENTITIES: list = []
BLOCKING_ENTITY_DOMAINS = ["input_boolean", "binary_sensor", "switch", "schedule", "calendar"]

# Install now / Skip / Snooze buttons on the pre-update mobile notification
CONF_ACTIONABLE_NOTIFICATIONS = "actionable_notifications"
DEFAULT_ACTIONABLE_NOTIFICATIONS = True
MOBILE_ACTION_EVENT = "mobile_app_notification_action"
ACTION_PREFIX = "HA_AUTO_UPDATER"
ACTION_INSTALL_NOW = "INSTALL_NOW"
ACTION_SKIP_RUN = "SKIP_RUN"
ACTION_SNOOZE = "SNOOZE"
PRE_UPDATE_NOTIFICATION_TAG = "ha_auto_updater_pre_update"

# Preview of what the next run would do
SERVICE_DRY_RUN = "dry_run"

# When each pending version was first seen, for the release cooldown
SEEN_STATE_FILE = "ha_auto_updater_seen.json"

# Health check after an install: is the app / device still working?
CONF_HEALTH_CHECK = "health_check"
DEFAULT_HEALTH_CHECK = True
HEALTH_SETTLE_SECONDS = 30      # let the app or device restart before looking
HEALTH_CHECK_SECONDS = 180      # keep looking this long before calling it unhealthy
HEALTH_POLL_SECONDS = 10

# Quiet hours: no automatic runs between these times (both empty = off)
CONF_QUIET_START = "quiet_start"
CONF_QUIET_END = "quiet_end"

# Skip one specific version of an update (a newer version is offered as normal)
SERVICE_SKIP_VERSION = "skip_version"
SERVICE_CLEAR_SKIPPED = "clear_skipped_version"
SKIPPED_STATE_FILE = "ha_auto_updater_skipped.json"

# Repairs issues
# Where an update comes from. HA 2026.11 absorbed HACS into core as the
# Marketplace and re-platformed every existing entity from "hacs" to
# "marketplace", so both names are in the wild: older installs keep the first,
# 2026.11 and later report the second. They share one category switch.
HACS_PLATFORM = "hacs"
MARKETPLACE_PLATFORM = "marketplace"
SOURCE_HACS = "HACS"
SOURCE_MARKETPLACE = "Marketplace"
SOURCE_ADDON = "App"  # HA renamed add-ons to apps; the constant and option keys keep the old name
SOURCE_FIRMWARE = "Firmware"
SOURCE_SYSTEM = "HA System"
SOURCE_CUSTOM = "Custom"
# Sources whose code only loads once Home Assistant restarts
CUSTOM_REPO_SOURCES = (SOURCE_HACS, SOURCE_MARKETPLACE)

# Translation keys the Marketplace raises on a failed install, and what we
# tell the user instead of an empty HomeAssistantError.
MARKETPLACE_WARNING_KEY = "warning_not_accepted"
MARKETPLACE_INSTALLED_KEY = "version_already_installed"

ISSUE_MARKETPLACE_WARNING = "marketplace_warning_not_accepted"
ISSUE_QUARANTINED_PREFIX = "quarantined_"
ISSUE_BACKUP_FAILING = "backup_failing"
BACKUP_FAILURE_ISSUE_THRESHOLD = 2

EVENT_RUN_COMPLETE = "ha_auto_updater_run"

# History note on a run that found nothing to install; consecutive ones are folded together
NO_UPDATES_NOTE = "No updates available"
SETTINGS_STATE_FILE = "ha_auto_updater_settings.json"
