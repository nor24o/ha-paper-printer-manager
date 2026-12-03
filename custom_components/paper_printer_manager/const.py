"""Constants for the Paper Printer Manager integration."""

DOMAIN = "paper_printer_manager"

CONF_BASE_URL = "base_url"
CONF_API_TOKEN = "api_token"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_PRINTER_ID = "printer_id"

DEFAULT_BASE_URL = "http://localhost:8099"
DEFAULT_SCAN_INTERVAL = 15

PLATFORMS = ["sensor", "binary_sensor", "switch", "button"]

SERVICE_PRINT_FILE = "print_file"
SERVICE_PRINT_TEXT = "print_text"
SERVICE_REPRINT_JOB = "reprint_job"
SERVICE_TRIGGER_SCAN = "trigger_scan"
SERVICE_CANCEL_JOB = "cancel_job"
SERVICE_RELEASE_JOB = "release_job"
