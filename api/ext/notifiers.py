from typing import Any

from apprise import Apprise, AppriseAsset
from apprise.manager_plugins import NotificationManager

ALLOWED_SCHEMAS = ["tgram", "discord", "slack", "pover", "spush", "matrix"]
EMAIL_PROVIDER = "E-Mail"
FIXED_PARAMS = {"matrix": {"schema": "matrixs", "host": "matrix.org", "mode": "off"}}
HIDDEN_PARAMS = {"matrix": {"port", "path", *FIXED_PARAMS["matrix"]}}
USELESS_PARAMS = ["rto", "cto", "overflow", "verify", "emojis", "image"]
FILE_LOADING_PARAMS = ["template"]
RETRY_PARAMS = ["retry", "wait", "optional"]
UNSAFE_PARAMS = ["redirect", *FILE_LOADING_PARAMS, *RETRY_PARAMS]
ASSET = AppriseAsset(http_redirects=False)

NotificationManager().enable_only(*ALLOWED_SCHEMAS)


def all_notifers() -> list[dict[str, Any]]:
    return Apprise().details("en")["schemas"]


def get_notifier(name: str) -> dict[str, Any] | None:
    res = list(filter(lambda x: str(x["service_name"]) == name, all_notifers()))
    return None if not res else res[0]


def merge_details(schema: dict[str, Any]) -> dict[str, Any]:
    a = schema["details"]["args"]
    a.update(schema["details"]["tokens"])
    return a


def get_schema_name(schema: dict[str, Any]) -> str:
    return schema["details"]["tokens"]["schema"]["values"][0]


def get_hidden_params(schema: dict[str, Any]) -> set[str]:
    return HIDDEN_PARAMS.get(get_schema_name(schema), set())


def get_destination_error(schema: dict[str, Any], data: dict[str, Any]) -> str | None:
    fixed = FIXED_PARAMS.get(get_schema_name(schema))
    if fixed is None or str(data.get("host") or fixed["host"]) == fixed["host"]:
        return None
    return f"{schema['service_name']} can only send to {fixed['host']}"


def get_safe_data(schema: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    supported = merge_details(schema).keys() - {*USELESS_PARAMS, *UNSAFE_PARAMS} - get_hidden_params(schema)
    return {key: value for key, value in data.items() if key in supported}


def prepare_param(kv: tuple[str, Any], need_required: bool) -> str | dict[str, Any]:
    return kv[0] if need_required else {"key": kv[0], "name": kv[1].get("name", kv[0]), "type": kv[1].get("type", "string")}


def get_params(schema: dict[str, Any], need_required: bool = False) -> list[str | dict[str, Any]]:
    in_group = set()

    list_of_sets = [
        x[1]["group"]
        for x in filter(
            lambda kv: "group" in kv[1],
            merge_details(schema).items(),
        )
    ]
    for s in list_of_sets:
        in_group |= s
    return [
        prepare_param(x, need_required)
        for x in filter(
            lambda kv: (
                kv[0] != "schema"
                and "required" in kv[1]
                and (kv[1]["required"] or not need_required or kv[0] == "targets")
                and "alias_of" not in kv[1]
                and kv[0] not in in_group
                and kv[0] not in USELESS_PARAMS
                and kv[0] not in UNSAFE_PARAMS
                and kv[0] not in get_hidden_params(schema)
            ),
            merge_details(schema).items(),
        )
    ]
