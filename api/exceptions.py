class BitcartError(Exception):
    """Generic error class for all errors raised"""


class TemplateDoesNotExistError(BitcartError):
    """Template does not exist and has no default"""


class TemplateLoadError(BitcartError):
    """Failed to load template file from disk"""


class TemplateRenderError(BitcartError):
    """A built-in default template failed to render"""


class RendererUnavailableError(BitcartError):
    """The template renderer could not produce a result"""


class ExchangeRateError(BitcartError):
    """No exchange rate could be used"""


class ExchangeRatesUnavailableError(ExchangeRateError):
    """The worker did not answer an exchange rates request"""


class EmailSendError(BitcartError):
    """Email is not configured or could not be delivered"""


class EmailNotConfiguredError(EmailSendError):
    """Email settings are missing, so nothing was sent"""


class NotificationSendError(BitcartError):
    """A notification provider could not deliver a notification"""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class RateUnavailableError(ExchangeRateError):
    """No valid exchange rate for a currency pair"""

    def __init__(self, left: str, right: str) -> None:
        super().__init__(f"No exchange rate available for {left}_{right}")
        self.left = left
        self.right = right
