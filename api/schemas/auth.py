from typing import Any

from pydantic import EmailStr

from api.schemas.base import Schema
from api.schemas.misc import Password
from api.schemas.tokens import CreateDBToken


# TODO: different schemas based on tfa_types
class AuthResponse(CreateDBToken):
    id: str | None = None
    access_token: str | None
    token_type: str
    tfa_required: bool
    tfa_code: str | None
    tfa_types: list[str]
    user_id: str = ""


class VerifyTOTP(Schema):
    code: str


class TOTPAuth(VerifyTOTP):
    token: str


class FIDO2Auth(Schema):
    token: str
    auth_host: str


class LoginFIDOData(Schema):
    auth_host: str


class RegisterFidoData(Schema):
    name: str


class RegisterFIDO2Begin(LoginFIDOData):
    password: str


class EnableTOTP(VerifyTOTP):
    password: str


class ChangePassword(Schema):
    old_password: str
    password: Password
    logout_all: bool = False


class ConfirmPassword(Schema):
    password: str


class ResetPasswordData(Schema):
    email: EmailStr
    captcha_code: str = ""


class VerifyEmailData(ResetPasswordData):
    pass


class ResetPasswordFIDO2Begin(LoginFIDOData):
    code: str


class ResetPasswordFIDO2Credential(LoginFIDOData):
    credential: dict[str, Any]


class ResetPasswordFinalize(Schema):
    code: str
    password: Password
    logout_all: bool = True
    totp_code: str = ""
    fido2: ResetPasswordFIDO2Credential | None = None


class EmailVerifyFinalize(Schema):
    code: str
    password: str = ""


class EmailVerifyResponse(Schema):
    success: bool
    token: str | None
