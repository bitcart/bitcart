import enum
import string

from bitcart import COINS as _COINS  # type: ignore # TODO: mypy not supporting dynamic __all__?

from api.version import VERSION as VERSION  # re-export

WEBSITE = "https://bitcart.ai"  # Bitcart official site
GIT_REPO_URL = "https://github.com/bitcart/bitcart"  # Bitcart github repository
DOCKER_REPO_URL = "https://github.com/bitcart/bitcart-docker"  # Bitcart Docker Packaging repository
FEE_ETA_TARGETS = [25, 10, 5, 2, 1]  # supported target blocks confirmation ETA fee
EVENTS_CHANNEL = "events"  # default redis channel for event system (inter-process communication)
LOGSERVER_PORT = 9020  # port for logserver in the worker
ALPHABET = string.ascii_letters  # used by ID generator
SUPPORTED_CRYPTOS = {coin.lower(): obj.friendly_name for (coin, obj) in _COINS.items()}  # all cryptos supported by the SDK
HTTPS_REVERSE_PROXIES = [
    "nginx-https"
]  # reverse proxies supporting https; NOTE: maybe this could be used by accessing generator package?
ID_LENGTH = 26  # default length of IDs of all objects except for invoice
PUBLIC_ID_LENGTH = 22  # The length of invoice and products ids; should be shorter than usual for better UX
MAX_LIGHTNING_DESCRIPTION_BYTES = 639  # the most a BOLT11 description field can hold
LIGHTNING_DESCRIPTION_RENDER_TIMEOUT = 1  # a customer is waiting for the invoice, a blank description is acceptable
PASSWORD_MIN_LENGTH = 8  # shortest password that can be set, same as the admin panel requires
RESET_TOKEN_BYTES = 32  # 256-bit tokens for URL-based reset flows
RESET_REQUEST_MAX_ATTEMPTS = 5  # max reset emails per user per hour
RESET_FINALIZE_MAX_ATTEMPTS = 10  # max finalize attempts per IP per hour
RESET_RATE_WINDOW = 60 * 60  # fixed window in seconds
TEMPLATE_TEST_MAX_ATTEMPTS = 30  # max template test renders per user per minute
TEMPLATE_TEST_RATE_WINDOW = 60  # fixed window in seconds
TEMPLATE_ALERT_WINDOW = 60 * 60  # seconds between alerts for the same template and store
NOTIFICATION_RETRY_OFFSETS = (10, 60, 5 * 60, 15 * 60)  # seconds from the first attempt to each retry
NOTIFICATION_MAX_AGE = 30 * 60  # seconds after which an undelivered notification is dropped
TEMPLATE_MAX_SOURCE_LINE_LENGTH = 200  # single-line templates would otherwise fill error reports
CONFIGURATOR_SSH_MAX_ATTEMPTS = 10  # max configurator SSH attempts per IP per hour
CONFIGURATOR_SSH_RATE_WINDOW = 60 * 60  # fixed window in seconds
# as supported by backup.sh
BACKUP_PROVIDERS = ["local", "scp", "s3"]
BACKUP_FREQUENCIES = ["daily", "weekly", "monthly"]
STR_TO_BOOL_MAPPING = {
    "true": True,
    "yes": True,
    "1": True,
    "false": False,
    "no": False,
    "0": False,
}  # common str -> bool conversions
# due to many exchanges lacking more than 8 digits, we limit eth-based divisibility for invoices to 8
MAX_CONTRACT_DIVISIBILITY = 8
PLUGINS_SCHEMA_URL = "https://bitcart.ai/schemas/plugin/1.3.0/plugin.schema.json"
SHORT_EXPIRATION = 60 * 60  # used for temporary codes
TFA_RECOVERY_ALPHABET = "23456789BCDFGHJKMNPQRTVWXY".lower()  # avoid confusing chars
TFA_RECOVERY_LENGTH = 5  # each part has 5 chars
TFA_LOGIN_EXPIRATION = 60 * 15  # how long a login waits for the second factor
TFA_TOTP_DRIFT_STEPS = 1  # TOTP steps before and after the current one whose codes are accepted
TFA_PENDING_MAX_ATTEMPTS = 5  # wrong second factors until a login or password reset code stops working
TFA_PENDING_ATTEMPTS_WINDOW = 60 * 60  # must not be shorter than the lifetime of the codes above
TFA_USER_MAX_ATTEMPTS = 10  # wrong codes per user in the window below, reset by a correct code
TFA_USER_ATTEMPTS_WINDOW = 60 * 60  # fixed window in seconds
TFA_ALERT_MIN_ATTEMPTS = 3  # wrong codes in the user window above before the user is emailed
TFA_ALERT_WINDOW = 60 * 60  # seconds between emails about wrong two-factor codes
FIDO2_REGISTER_KEY = "fido2_register_cache"
FIDO2_LOGIN_KEY = "fido2_login_cache"
FIDO2_RESET_KEY = "fido2_reset_cache"
VERIFY_CODE_LENGTH = 8  # human-typeable email verification code length
VERIFY_EMAIL_EXPIRATION = 60 * 15  # 15 minutes
CAPTCHA_TIMEOUT = 10  # seconds to wait for the captcha provider
DEFAULT_SENDMAIL_SUBJECT = "Thank you for your order"  # used in api/invoices.py
HTTPS_REVERSE_PROXIES = ["nginx-https"]


class AuthScopes(enum.StrEnum):
    SERVER_MANAGEMENT = "server_management"
    TOKEN_MANAGEMENT = "token_management"  # noqa: S105
    WALLET_MANAGEMENT = "wallet_management"
    STORE_MANAGEMENT = "store_management"
    DISCOUNT_MANAGEMENT = "discount_management"
    PRODUCT_MANAGEMENT = "product_management"
    INVOICE_MANAGEMENT = "invoice_management"
    PAYOUT_MANAGEMENT = "payout_management"
    NOTIFICATION_MANAGEMENT = "notification_management"
    TEMPLATE_MANAGEMENT = "template_management"
    FILE_MANAGEMENT = "file_management"
    METRICS_MANAGEMENT = "metrics_management"
    FULL_CONTROL = "full_control"


class CaptchaAction(enum.StrEnum):
    LOGIN = "login"
    REGISTER = "register"
    FORGOT_PASSWORD = "forgot_password"  # noqa: S105
    VERIFY_EMAIL = "verify_email"


CRUD_MODELS = [
    "discounts",
    "files",
    "invoices",
    "notifications",
    "payouts",
    "products",
    "stores",
    "templates",
    "wallets",
]


class PayoutStatus:
    PENDING = "pending"
    APPROVED = "approved"
    CANCELLED = "cancelled"
    FAILED = "failed"
    SENT = "sent"
    COMPLETE = "complete"


SENT_PAYOUT_STATUSES = [PayoutStatus.SENT, PayoutStatus.COMPLETE]


def get_max_confirmation_watch(currency: str) -> int:
    match currency:
        case "xmr":
            return 32
        case "default" | _:
            return 10


MAX_CONFIRMATION_WATCH = get_max_confirmation_watch("default")  # maximum number of confirmations to save
