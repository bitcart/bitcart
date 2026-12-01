from typing import Any

from dishka import FromDishka
from dishka.integrations.fastapi import DishkaRoute
from fastapi import APIRouter, HTTPException, Query, Request, Security

from api import models, utils
from api.constants import AuthScopes, CaptchaAction
from api.exceptions import EmailSendError
from api.logging import get_exception_message, get_logger
from api.schemas.auth import (
    ChangePassword,
    ConfirmPassword,
    EmailVerifyFinalize,
    EmailVerifyResponse,
    EnableTOTP,
    RegisterFIDO2Begin,
    ResetPasswordData,
    ResetPasswordFIDO2Begin,
    ResetPasswordFinalize,
    VerifyEmailData,
)
from api.schemas.users import (
    CreateUser,
    DisplayUser,
    DisplayUserWithToken,
    ManagedUser,
    TOTPSetup,
    UpdateUser,
    UserPreferences,
)
from api.services.auth import AuthService
from api.services.crud.users import UserService
from api.types import PasswordHasherProtocol
from api.utils.routing import create_crud_router

logger = get_logger(__name__)

router = APIRouter(route_class=DishkaRoute)


@router.get("/me", response_model=DisplayUser)
async def me(user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT])) -> Any:
    return user


@router.post("/me/settings", response_model=DisplayUser)
async def set_settings(
    settings: UserPreferences,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.FULL_CONTROL]),
) -> Any:
    await user.set_json_key("settings", settings)
    return user


# NOTE: it is a good practice not to return any information whether the user exists in the system
@router.post("/reset_password")
async def reset_password(
    request: Request,
    auth_service: FromDishka[AuthService],
    user_service: FromDishka[UserService],
    data: ResetPasswordData,
) -> Any:
    await auth_service.captcha_flow(data.captcha_code, CaptchaAction.FORGOT_PASSWORD, utils.routing.get_client_ip(request))
    user = await user_service.get_or_none(None, email=data.email)
    if not user:
        return True
    await user_service.reset_user_password(user)
    return True


@router.post("/reset_password/finalize")
async def finalize_password_reset(request: Request, user_service: FromDishka[UserService], data: ResetPasswordFinalize) -> Any:
    client_ip = utils.routing.get_client_ip(request) or "unknown"
    return await user_service.finalize_password_reset(data.code, data, client_ip)


@router.post(
    "/reset_password/fido2/begin",
    response_model=dict[str, Any],
    description="Start confirming a password reset with a security key",
)
async def begin_password_reset_fido2(
    request: Request, user_service: FromDishka[UserService], data: ResetPasswordFIDO2Begin
) -> Any:
    client_ip = utils.routing.get_client_ip(request) or "unknown"
    return await user_service.begin_password_reset_fido2(data, client_ip)


@router.post("/verify")
async def send_verification_email(
    request: Request,
    auth_service: FromDishka[AuthService],
    user_service: FromDishka[UserService],
    data: VerifyEmailData,
    auth_user: models.User | None = Security(
        utils.authorization.optional_auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]
    ),
) -> Any:
    if not auth_user:
        await auth_service.captcha_flow(data.captcha_code, CaptchaAction.VERIFY_EMAIL, utils.routing.get_client_ip(request))
    user = await user_service.get_or_none(None, email=data.email)
    if user and user.is_verified and auth_user:
        raise HTTPException(422, "User is already verified")
    if not user or user.is_verified:
        return True
    try:
        await user_service.send_verification_email(user)
    except EmailSendError as e:
        if auth_user:
            raise
        logger.warning(f"User {user.id}: failed to email the verification link: {get_exception_message(e)}")
    return True


@router.post("/verify/finalize", response_model=EmailVerifyResponse)
async def finalize_email_verification(
    user_service: FromDishka[UserService],
    request: Request,
    data: EmailVerifyFinalize,
    add_token: bool = Query(False),
) -> Any:
    client_ip = utils.routing.get_client_ip(request) or "unknown"
    return await user_service.finalize_email_verification(data.code, add_token, client_ip, data.password)


def require_current_password(password_hasher: PasswordHasherProtocol, user: models.User, password: str) -> None:
    if not password_hasher.verify_password(password, user.hashed_password):
        raise HTTPException(422, "Invalid password")


@router.post("/password")
async def change_password(
    password_hasher: FromDishka[PasswordHasherProtocol],
    user_service: FromDishka[UserService],
    data: ChangePassword,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    require_current_password(password_hasher, user, data.old_password)
    await user_service.change_password(user, data.password, data.logout_all)
    return True


@router.get("/2fa/totp/setup", response_model=TOTPSetup, description="Get the TOTP secret to set up two-factor authentication")
async def get_totp_setup(
    user_service: FromDishka[UserService],
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    return await user_service.get_totp_setup(user)


@router.post("/2fa/totp/verify")
async def verify_totp(
    password_hasher: FromDishka[PasswordHasherProtocol],
    user_service: FromDishka[UserService],
    data: EnableTOTP,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    require_current_password(password_hasher, user, data.password)
    return await user_service.verify_totp(user, data.code)


@router.post("/2fa/disable")
async def disable_totp(
    password_hasher: FromDishka[PasswordHasherProtocol],
    user_service: FromDishka[UserService],
    data: ConfirmPassword,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    require_current_password(password_hasher, user, data.password)
    return await user_service.disable_totp(user)


@router.post("/2fa/fido2/register/begin")
async def register_fido2(
    password_hasher: FromDishka[PasswordHasherProtocol],
    user_service: FromDishka[UserService],
    auth_data: RegisterFIDO2Begin,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    require_current_password(password_hasher, user, auth_data.password)
    return await user_service.register_fido2_begin(user, auth_data)


@router.post("/2fa/fido2/register/complete")
async def fido2_complete_registration(
    user_service: FromDishka[UserService],
    request: Request,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    return await user_service.fido2_complete_registration(user, request)


@router.delete("/2fa/fido2/{device_id}")
async def fido2_delete_device(
    password_hasher: FromDishka[PasswordHasherProtocol],
    user_service: FromDishka[UserService],
    device_id: str,
    data: ConfirmPassword,
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.TOKEN_MANAGEMENT]),
) -> Any:
    require_current_password(password_hasher, user, data.password)
    return await user_service.fido2_delete_device(user, device_id)


@router.get("/stats")
async def get_stats(
    user_service: FromDishka[UserService],
    user: models.User = Security(utils.authorization.auth_dependency, scopes=[AuthScopes.FULL_CONTROL]),
) -> Any:
    return await user_service.get_stats(user)


create_crud_router(
    CreateUser,
    UpdateUser,
    ManagedUser,
    UserService,
    router=router,
    disabled_endpoints={"create": True},
    required_scopes=[AuthScopes.SERVER_MANAGEMENT],
)


@router.post("", response_model=DisplayUserWithToken)
async def create_user(
    request: Request,
    data: CreateUser,
    service: FromDishka[UserService],
    auth_service: FromDishka[AuthService],
    auth_user: models.User | None = Security(
        utils.authorization.optional_auth_dependency, scopes=[AuthScopes.SERVER_MANAGEMENT]
    ),
) -> Any:
    await service.check_can_create(auth_user)
    if auth_user is None:
        await auth_service.captcha_flow(data.captcha_code, CaptchaAction.REGISTER, utils.routing.get_client_ip(request))
    return await service.create_with_token(data, auth_user)
