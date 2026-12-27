"""Constants of the My Cloud integration."""

DOMAIN = "mycloud"
INTEGRATION_VERSION = "1.5.0"

HOST = "Host"
USERNAME = "Username"
PASSWORD = "Password"
VERSION = "Version"

CONF_UPDATE_INTERVAL = "update_interval"
CONF_POWER_PROBE_INTERVAL = "power_probe_interval"
CONF_POWER_PROBE_METHOD = "power_probe_method"
PROBE_METHOD_HDPARM = "hdparm"
PROBE_METHOD_SMARTCTL_SAT = "smartctl_sat"
DEFAULT_POWER_PROBE_METHOD = PROBE_METHOD_HDPARM
CONF_SLEEP_AWARE_ENABLED = "sleep_aware_enabled"
CONF_SSH_PORT = "ssh_port"
CONF_SSH_USERNAME = "ssh_username"
CONF_SSH_PASSWORD = "ssh_password"
CONF_DRIVE_DEVICES = "drive_devices"

DEFAULT_UPDATE_INTERVAL = 600
DEFAULT_POWER_PROBE_INTERVAL = 10
LEGACY_DEFAULT_POWER_PROBE_INTERVAL = 60
# Upper bound in seconds for one complete WD API snapshot.
API_TIMEOUT = 60
# Upper bound in seconds for each SSH probe stage (connect, command, cleanup).
POWER_PROBE_TIMEOUT = 5.0
# After failed probes the next one waits interval * 2**failures, up to this.
MAX_POWER_PROBE_BACKOFF = 900
# A repair issue is raised once a fixable probe failure repeated this often.
PROBE_ISSUE_THRESHOLD = 3
DEFAULT_SSH_PORT = 22
DEFAULT_SSH_USERNAME = "root"
DEFAULT_DRIVE_DEVICES = "/dev/sda,/dev/sdc"

CACHE_STORE_VERSION = 1
CACHE_STORE_KEY = f"{DOMAIN}.sleep_aware"
