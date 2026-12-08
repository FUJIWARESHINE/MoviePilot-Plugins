"""聚影签到 —— MoviePilot v3 插件。

1:1 复刻 MoviePilot-Plugins(odomu) 中 cloudsubscribe 的聚影签到链路：
同一套 WebAPI、同一套登录/CSRF/令牌刷新逻辑、同样的普通与幸运签到二选一规则，
以及签到成功后自动领取当日幸运奖池。

与宿主对话的部分改成独立插件形态：账号密码在插件内配置，令牌持久化在插件数据里，
签到历史只保留本插件自己的记录（默认 60 条）。
"""
from __future__ import annotations

import functools
import random
import threading
import time
import traceback
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import requests
from apscheduler.triggers.cron import CronTrigger

# MoviePilot v3 把插件契约移到了 app.sdk.*，但不同小版本落点不完全一致：
# v3.3.x 的 app.plugins 只剩命名空间，v3.0.x 仍把 _PluginBase 放在包根。
# 这里按「新入口优先、旧入口兜底」导入，避免加载期直接 ImportError。
try:
    from app.sdk.plugin import _PluginBase
except ImportError:  # pragma: no cover - 兼容 v3.0.x
    from app.plugins import _PluginBase

from app.schemas.types import EventType

try:
    # v3.1+ 把通知类型改名为 MessageType（取值不变）
    from app.schemas.types import MessageType as _MessageType

    SITE_MESSAGE = _MessageType.SiteMessage
except ImportError:  # pragma: no cover - 兼容旧版 NotificationType
    from app.schemas.types import NotificationType as _MessageType  # type: ignore

    SITE_MESSAGE = _MessageType.SiteMessage

try:
    from app.sdk.config import settings
    from app.sdk.events import Event, eventmanager
    from app.sdk.logging import logger
except ImportError:  # pragma: no cover - 兼容 v3.0.x 旧落点
    from app.core.config import settings  # type: ignore
    from app.core.event import Event, eventmanager  # type: ignore
    from app.log import logger  # type: ignore

# 请求异常分类：仅对连接类异常做重试，避免把业务错误重放成重复签到
TRANSIENT_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.SSLError,
)

_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5", "socks5h"})


def normalize_proxy_address(proxy: Any) -> str:
    """把平台代理配置规范成 ``scheme://host:port``，非法值返回空串。"""
    value = str(proxy or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        value = f"http:{value}"
    elif "://" not in value:
        value = f"http://{value}"
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in _PROXY_SCHEMES or not parsed.hostname:
            return ""
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        userinfo = ""
        if parsed.username is not None:
            userinfo = quote(unquote(parsed.username), safe="")
            if parsed.password is not None:
                userinfo += f":{quote(unquote(parsed.password), safe='')}"
            userinfo += "@"
        netloc = f"{userinfo}{host}"
        if parsed.port is not None:
            netloc += f":{parsed.port}"
        return urlunsplit((parsed.scheme.lower(), netloc, "", "", ""))
    except (TypeError, ValueError):
        return ""


def build_proxies(proxy: Any) -> Optional[Dict[str, str]]:
    value = normalize_proxy_address(proxy)
    return {"http": value, "https": value} if value else None


def request_error_summary(error: BaseException) -> str:
    """返回不包含请求地址与凭据的异常摘要。"""
    name = type(error).__name__
    code = getattr(error, "code", 0)
    try:
        code_value = int(code or 0)
    except (TypeError, ValueError):
        code_value = 0
    return f"{name} (curl {code_value})" if code_value else name


class JuyingError(RuntimeError):
    """聚影登录、签到或奖池领取失败。"""

    def __init__(self, message: str, code: str = "juying_error"):
        super().__init__(message)
        self.code = code


class JuyingClient:
    """维护聚影 CSRF、登录令牌和受控 JSON 请求（对照 cloudsubscribe 原实现）。"""

    BASE_URL = "https://www.jying.top"
    _HEADERS = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    }

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str = BASE_URL,
        proxy: Any = None,
        request_timeout: int = 30,
        request_interval: float = 1.0,
        load_session: Optional[Callable[[], Any]] = None,
        save_session: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.base_url = str(base_url or self.BASE_URL).rstrip("/")
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self._proxies = build_proxies(proxy)
        self._request_timeout = max(5, min(int(request_timeout or 30), 60))
        self._request_interval = max(1.0, min(float(request_interval or 1.0), 10.0))
        self._load_session = load_session
        self._save_session = save_session
        self._lock = threading.RLock()
        self._last_request_at = 0.0
        self._cooldown_until = 0.0
        self._user_id_cache = 0
        self._token = ""
        self._session = self._create_session()
        self._restore_token()

    # ---------------------------------------------------------- 会话与令牌

    @classmethod
    def _create_session(cls) -> requests.Session:
        session = requests.Session()
        session.headers.update(cls._HEADERS)
        return session

    @property
    def _timeout(self) -> Tuple[int, int]:
        return min(15, self._request_timeout), self._request_timeout

    @property
    def is_configured(self) -> bool:
        return bool(self.username and self.password)

    def _reset_transport(self) -> None:
        """连接类异常后重建会话，保留已拿到的 Cookie。"""
        try:
            cookies = self._session.cookies.get_dict()
        except Exception:
            cookies = {}
        try:
            self._session.close()
        except Exception:
            pass
        self._session = self._create_session()
        for name, value in cookies.items():
            try:
                self._session.cookies.set(name, value)
            except Exception:
                continue

    def _restore_token(self) -> None:
        if not self._load_session:
            return
        try:
            data = self._load_session() or {}
            if not isinstance(data, dict):
                return
            if str(data.get("username") or "").strip() != self.username:
                return
            token = str(data.get("token") or "").strip()
            if token:
                self._token = token
                logger.debug("聚影签到：已恢复持久化登录状态")
        except Exception as error:
            logger.debug(f"聚影签到：恢复登录状态失败：{error}")

    def _set_token(self, token: str = "") -> None:
        self._token = str(token or "").strip()
        if not self._save_session:
            return
        try:
            self._save_session(
                {
                    "username": self.username,
                    "token": self._token,
                    "updated_at": int(time.time()),
                }
                if self._token
                else {}
            )
        except Exception as error:
            logger.debug(f"聚影签到：持久化登录状态失败：{error}")

    def _csrf_headers(self) -> Dict[str, str]:
        headers = {"Origin": self.base_url, "Referer": f"{self.base_url}/"}
        csrf_token = str(self._session.cookies.get("csrftoken") or "")
        if csrf_token:
            headers["X-CSRFToken"] = csrf_token
        return headers

    @staticmethod
    def _json_response(response: requests.Response) -> bool:
        return "application/json" in str(
            response.headers.get("content-type") or ""
        ).casefold()

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    # ---------------------------------------------------------- 限速与请求

    def _ensure_available(self) -> None:
        if not self.is_configured:
            raise JuyingError("聚影账号或密码未配置", "juying_not_configured")
        if self._cooldown_until > time.monotonic():
            raise JuyingError("聚影请求暂时受限，请稍后重试", "juying_rate_limited")

    def _throttle(self) -> None:
        """按配置间隔串行放行请求，带 0~25% 抖动。"""
        wait = self._request_interval * random.uniform(1.0, 1.25) - (
            time.monotonic() - self._last_request_at
        )
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    def _send(
        self,
        method: str,
        url: str,
        *,
        retry_connection: bool,
        **kwargs: Any,
    ) -> requests.Response:
        """执行一次请求；连接类异常时重建会话并指数退避重试。"""
        attempts = 3 if retry_connection else 1
        delay = 0.75
        last_error: Optional[BaseException] = None
        for attempt in range(attempts):
            self._throttle()
            try:
                return self._session.request(
                    method, url, proxies=self._proxies, timeout=self._timeout, **kwargs
                )
            except TRANSIENT_EXCEPTIONS as error:
                last_error = error
                if attempt >= attempts - 1:
                    raise
                logger.debug(
                    f"聚影签到：请求异常 {request_error_summary(error)}，"
                    f"{delay:.2f} 秒后第 {attempt + 1} 次重试"
                )
                self._reset_transport()
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
        raise JuyingError(
            f"聚影请求失败：{request_error_summary(last_error or RuntimeError())}",
            "juying_request_failed",
        )

    def _login(self, force: bool = False) -> None:
        self._ensure_available()
        if self._token and not force:
            return
        with self._lock:
            if not force:
                self._restore_token()
                if self._token:
                    return
            try:
                csrf_response = self._send(
                    "GET",
                    f"{self.base_url}/api/csrf/",
                    retry_connection=True,
                )
            except requests.exceptions.RequestException as error:
                raise JuyingError(
                    f"聚影登录初始化失败：{request_error_summary(error)}",
                    "juying_login_failed",
                ) from error
            if csrf_response.status_code != 200:
                raise JuyingError(
                    f"聚影 CSRF 初始化失败（HTTP {csrf_response.status_code}）",
                    "juying_login_failed",
                )
            try:
                response = self._send(
                    "POST",
                    f"{self.base_url}/api/app/login/",
                    retry_connection=False,
                    json={"username": self.username, "password": self.password},
                    headers=self._csrf_headers(),
                )
            except requests.exceptions.RequestException as error:
                raise JuyingError(
                    f"聚影登录失败：{request_error_summary(error)}",
                    "juying_login_failed",
                ) from error
            payload: Dict[str, Any] = {}
            if self._json_response(response):
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
            if response.status_code != 200 or not isinstance(payload, dict):
                message = (
                    str(payload.get("message") or "")
                    if isinstance(payload, dict)
                    else ""
                )
                raise JuyingError(
                    message or f"聚影登录失败（HTTP {response.status_code}）",
                    "juying_login_failed",
                )
            token = str(payload.get("token") or "").strip()
            if not token:
                raise JuyingError(
                    str(payload.get("message") or "聚影登录未返回会话令牌"),
                    "juying_login_failed",
                )
            self._set_token(token)

    def request_json(
        self,
        method: str,
        path: str,
        *,
        retry_auth: bool = True,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """执行带登录态的聚影 JSON 请求。"""
        with self._lock:
            self._login()
            headers = dict(kwargs.pop("headers", {}) or {})
            headers.update(self._csrf_headers())
            headers["X-App-User-Token"] = self._token
            try:
                response = self._send(
                    method,
                    f"{self.base_url}{path}",
                    retry_connection=str(method or "").upper() in {"GET", "HEAD"},
                    headers=headers,
                    **kwargs,
                )
            except requests.exceptions.RequestException as error:
                raise JuyingError(
                    f"聚影请求失败：{request_error_summary(error)}",
                    "juying_request_failed",
                ) from error

            refreshed = str(response.headers.get("x-refreshed-token") or "").strip()
            if refreshed:
                self._set_token(refreshed)

            if response.status_code == 401 and retry_auth:
                self._set_token()
                self._login(force=True)
                return self.request_json(
                    method, path, retry_auth=False, **kwargs
                )
            if response.status_code == 429:
                retry_after = response.headers.get("retry-after") or ""
                try:
                    seconds = max(30, min(120, int(float(retry_after))))
                except (TypeError, ValueError):
                    seconds = 60
                self._cooldown_until = time.monotonic() + seconds
                raise JuyingError(
                    "聚影请求过于频繁，已临时暂停", "juying_rate_limited"
                )
            if response.status_code >= 400:
                message = ""
                if self._json_response(response):
                    try:
                        body = response.json()
                        message = str(
                            body.get("message") or body.get("detail") or ""
                        )
                    except ValueError:
                        pass
                raise JuyingError(
                    message or f"聚影请求失败（HTTP {response.status_code}）",
                    "juying_request_failed",
                )
            if not self._json_response(response):
                raise JuyingError(
                    "聚影返回了非 JSON 页面，接口响应协议异常或已改版",
                    "juying_schema_changed",
                )
            try:
                payload = response.json()
            except ValueError as error:
                raise JuyingError(
                    "聚影返回数据格式异常", "juying_schema_changed"
                ) from error
            if not isinstance(payload, dict):
                raise JuyingError(
                    "聚影返回数据格式异常", "juying_schema_changed"
                )
            return payload

    # ---------------------------------------------------------- 业务接口

    def get_account_info(self) -> Dict[str, Any]:
        """读取当前聚影账户及可用积分。"""
        payload = self.request_json("GET", "/api/app/profile/")
        user = payload.get("user") if isinstance(payload, dict) else None
        if (
            payload.get("status") != "success"
            or not isinstance(user, dict)
            or ("points" not in user and "reward_points" not in user)
        ):
            raise JuyingError(
                "聚影账户接口缺少积分字段", "juying_schema_changed"
            )
        raw_points = (
            user.get("points") if "points" in user else user.get("reward_points")
        )
        try:
            points = int(raw_points or 0)
        except (TypeError, ValueError) as error:
            raise JuyingError(
                "聚影账户积分格式异常", "juying_schema_changed"
            ) from error
        return {
            "name": str(user.get("username") or user.get("email") or "聚影用户"),
            "email": str(user.get("email") or ""),
            "username": str(user.get("username") or ""),
            "avatar": str(user.get("avatar") or ""),
            "points": max(0, points),
            "level": str(user.get("level_name") or ""),
            "upload_count": max(0, int(user.get("upload_count") or 0)),
            "favorite_count": max(0, int(user.get("favorite_count") or 0)),
            "checkin_days": max(0, int(user.get("checkin_days") or 0)),
            "registered_days": max(0, int(payload.get("registered_days") or 0)),
            "created_at": str(user.get("date_joined") or ""),
        }

    def get_checkin_stats(self) -> Dict[str, Any]:
        """读取聚影当日签到状态与奖励。"""
        payload = self.request_json("GET", "/api/app/checkin/stats/")
        if payload.get("status") != "success":
            raise JuyingError(
                "聚影签到状态接口返回异常", "juying_schema_changed"
            )
        return payload

    def _user_id(self) -> int:
        """取当前账户 id：幸运签到的写操作需要账户校验头。"""
        if self._user_id_cache > 0:
            return self._user_id_cache
        payload = self.request_json("GET", "/api/app/profile/")
        user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
        self._user_id_cache = int(user.get("id") or 0)
        return self._user_id_cache

    def get_luck_stats(self) -> Dict[str, Any]:
        """读取幸运签到状态：今日是否可参与、风险限额与概率表。"""
        payload = self.request_json("GET", "/api/app/checkin/luck/")
        if payload.get("status") != "success":
            raise JuyingError(
                "聚影幸运签到状态接口返回异常", "juying_schema_changed"
            )
        return payload

    def get_bonus_pool(self) -> Dict[str, Any]:
        """读取签到幸运奖池状态：剩余积分与今日可领取情况。"""
        payload = self.request_json("GET", "/api/app/checkin/bonus-pool/")
        if payload.get("status") != "success":
            raise JuyingError(
                "聚影签到奖池接口返回异常", "juying_schema_changed"
            )
        return payload

    def draw_luck(self) -> Dict[str, Any]:
        """执行幸运签到（与普通签到每日二选一，结果不可重抽）。"""
        stats = self.get_luck_stats()
        if stats.get("enabled") is False:
            raise JuyingError("聚影幸运签到未开放", "juying_luck_disabled")
        if stats.get("can_draw") is False:
            raise JuyingError(
                str(stats.get("can_draw_reason") or "聚影幸运签到今日不可参与"),
                "juying_luck_unavailable",
            )
        headers: Dict[str, str] = {}
        user_id = self._user_id()
        if user_id > 0:
            headers["X-Expected-App-User-Id"] = str(user_id)
        return self.request_json(
            "POST",
            "/api/app/checkin/luck/draw/",
            json={"accept_risk": True},
            headers=headers,
        )

    def claim_bonus_pool(self) -> Dict[str, Any]:
        """领取当日签到幸运奖池：免费每日一次，奖池无余额或已领取时跳过。"""
        payload = self.get_bonus_pool()
        pool = payload.get("pool") if isinstance(payload.get("pool"), dict) else {}
        if not pool:
            return {"success": False, "skipped": True, "message": "奖池信息缺失"}
        if pool.get("can_draw") is not True:
            return {
                "success": False,
                "skipped": True,
                "message": str(pool.get("can_draw_reason") or "今日奖池不可领取"),
            }
        pool_id = int(pool.get("id") or 0)
        if pool_id <= 0:
            return {"success": False, "skipped": True, "message": "奖池标识缺失"}
        result = self.request_json(
            "POST", "/api/app/checkin/bonus-pool/draw/", json={"pool_id": pool_id}
        )
        updated = result.get("pool") if isinstance(result.get("pool"), dict) else {}
        my_draw = (
            updated.get("my_draw") if isinstance(updated.get("my_draw"), dict) else {}
        )
        return {
            "success": True,
            "skipped": False,
            "title": str(updated.get("title") or pool.get("title") or ""),
            "award_points": int(my_draw.get("reward_points") or 0),
            "balance_after": my_draw.get("balance_after"),
            "message": str(result.get("message") or "幸运积分已到账"),
        }

    def _signin_normal(self) -> Dict[str, Any]:
        """普通签到：先读状态，未签到再执行。"""
        stats_before = self.get_checkin_stats()
        if bool(stats_before.get("checked_today")):
            return {
                "success": True,
                "already_checked_in": True,
                "status": "今日已签到",
                "message": "今天已经签到",
                "reward_points": stats_before.get("reward_points"),
                "signin_days": stats_before.get("my_total_days"),
            }
        payload: Dict[str, Any] = {}
        try:
            payload = self.request_json("POST", "/api/app/checkin/do/")
        except JuyingError:
            # 签到接口报错时以最新状态为准：真的签上了就不算失败
            if not self.get_checkin_stats().get("checked_today"):
                raise
        return {
            "success": True,
            "already_checked_in": False,
            "status": "签到成功",
            "message": str(payload.get("message") or "签到成功"),
            "reward_points": stats_before.get("reward_points"),
            "signin_days": self.get_checkin_stats().get("my_total_days"),
        }

    def _signin_luck(self) -> Dict[str, Any]:
        """幸运签到：最高 +50、最多扣 5，与普通签到每日二选一。"""
        stats = self.get_luck_stats()
        draw = stats.get("draw") if isinstance(stats.get("draw"), dict) else {}
        if draw:
            delta = int(draw.get("delta") or 0)
            return {
                "success": True,
                "already_checked_in": True,
                "status": "今日已完成幸运签到",
                "message": f"今日幸运签到结果 {delta:+d} 积分",
                "delta": delta,
                "balance_after": stats.get("user_points"),
            }
        try:
            payload = self.draw_luck()
        except JuyingError as error:
            if error.code == "juying_luck_unavailable":
                # 今日已选择普通签到：记为已签到，不当作失败
                return {
                    "success": True,
                    "already_checked_in": True,
                    "status": "今日已签到",
                    "message": str(error),
                }
            raise
        draw = payload.get("draw") if isinstance(payload.get("draw"), dict) else {}
        delta = int(draw.get("delta") or 0)
        return {
            "success": True,
            "already_checked_in": False,
            "status": "幸运签到成功",
            "message": str(payload.get("message") or f"幸运签到 {delta:+d} 积分"),
            "delta": delta,
            "balance_after": payload.get("user_points"),
        }

    def checkin(self, mode: str = "normal") -> Dict[str, Any]:
        """执行聚影每日签到（普通/幸运二选一），随后领取当日签到幸运奖池。"""
        normalized_mode = str(mode or "normal").strip().lower()
        if normalized_mode not in {"normal", "lucky"}:
            raise JuyingError("聚影签到模式无效", "invalid_mode")
        before = self.get_account_info()
        signin = (
            self._signin_luck()
            if normalized_mode == "lucky"
            else self._signin_normal()
        )
        bonus: Dict[str, Any] = {}
        if signin.get("success"):
            try:
                bonus = self.claim_bonus_pool()
            except JuyingError as error:
                bonus = {"success": False, "skipped": True, "message": str(error)}
        try:
            after = self.get_account_info()
        except JuyingError:
            # 账户接口失败时退回签到/奖池返回的余额，避免误判积分变化
            after = dict(before)
            balance = bonus.get("balance_after") or signin.get("balance_after")
            if balance is not None:
                after["points"] = balance

        points_before = int(before.get("points") or 0)
        points_after = int(after.get("points") or 0)
        if signin.get("already_checked_in"):
            signin_points = 0
        else:
            signin_points = int(
                signin.get("delta", signin.get("reward_points")) or 0
            )

        parts = [
            str(
                signin.get("status")
                or ("签到成功" if signin.get("success") else "签到失败")
            )
        ]
        if bonus.get("success"):
            parts.append(f"签到奖池 +{int(bonus.get('award_points') or 0)} 积分")
        elif not bonus.get("skipped") and bonus.get("message"):
            parts.append(f"奖池未领取：{bonus.get('message')}")
        success = bool(signin.get("success"))
        return {
            "success": success,
            "already_checked_in": bool(signin.get("already_checked_in")),
            "status": str(
                signin.get("status") or ("签到成功" if success else "签到失败")
            ),
            "message": "；".join(part for part in parts if part),
            "mode": normalized_mode,
            "signin_points": signin_points,
            "points_change": points_after - points_before,
            "points_before": points_before,
            "points_after": points_after,
            "signin_days": int(
                signin.get("signin_days") or after.get("checkin_days") or 0
            ),
            "bonus": bonus or None,
            "username": str(after.get("username") or before.get("name") or ""),
            "error_code": "",
        }


class JuyingSignin(_PluginBase):
    """聚影每日签到插件。"""

    plugin_name = "聚影签到"
    plugin_desc = "自动完成聚影每日签到（普通/幸运二选一），并领取当日签到幸运奖池"
    plugin_icon = "JuyingSignin.png"
    plugin_version = "1.0.2"
    plugin_author = "FUJIWARESHINE"
    plugin_config_prefix = "juyingsignin_"
    plugin_order = 22
    auth_level = 2

    MAX_HISTORY = 60
    DEFAULT_CRON = "0 8 * * *"
    RETRY_START_HOUR = 9
    RETRY_END_HOUR = 23
    SESSION_KEY = "auth_session"
    HISTORY_KEY = "history"

    # 类级默认值；可变对象在 __init__ 里按实例重建
    _enabled: bool = False
    _notify: bool = True
    _onlyonce: bool = False
    _cron: str = DEFAULT_CRON
    _mode: str = "normal"
    _base_url: str = JuyingClient.BASE_URL
    _username: str = ""
    _password: str = ""
    _use_proxy: bool = True
    _auto_retry: bool = False
    _retry_count: int = 2
    _clear: bool = False
    _lock: threading.Lock = threading.Lock()

    def __init__(self):
        super().__init__()
        self._enabled = False
        self._notify = True
        self._onlyonce = False
        self._cron = self.DEFAULT_CRON
        self._mode = "normal"
        self._base_url = JuyingClient.BASE_URL
        self._username = ""
        self._password = ""
        self._use_proxy = True
        self._auto_retry = False
        self._retry_count = 2
        self._clear = False
        self._lock = threading.Lock()

    # -------------------------------------------------------------- 生命周期

    def init_plugin(self, config: dict = None):
        """生效配置。异常必须内部消化，否则插件不会被加载。"""
        try:
            self.__do_init_plugin(config)
        except Exception as error:
            logger.error(f"聚影签到：初始化失败，已回退默认配置：{error}")
            logger.error(traceback.format_exc())

    def __do_init_plugin(self, config: dict = None):
        self.stop_service()
        if config:
            self._enabled = bool(config.get("enabled", False))
            self._notify = bool(config.get("notify", True))
            self._onlyonce = bool(config.get("onlyonce", False))
            self._cron = str(config.get("cron") or self.DEFAULT_CRON).strip()
            mode = str(config.get("mode") or "normal").strip().lower()
            self._mode = mode if mode in {"normal", "lucky"} else "normal"
            self._base_url = (
                str(config.get("base_url") or JuyingClient.BASE_URL).strip()
                or JuyingClient.BASE_URL
            ).rstrip("/")
            self._username = str(config.get("username") or "").strip()
            self._password = str(config.get("password") or "")
            self._use_proxy = bool(config.get("use_proxy", True))
            self._auto_retry = bool(config.get("auto_retry", False))
            try:
                self._retry_count = max(1, min(int(config.get("retry_count") or 2), 10))
            except (TypeError, ValueError):
                self._retry_count = 2
            self._clear = bool(config.get("clear", False))

        if self._clear:
            self.save_data(self.HISTORY_KEY, [])
            self._clear = False
            self.__sync_config()
            logger.info("聚影签到：已清空签到记录")

        if self._onlyonce:
            self._onlyonce = False
            self.__sync_config()
            logger.info("聚影签到：收到立即运行请求")
            threading.Thread(
                target=self.__run,
                kwargs={"trigger": "manual", "retry": False},
                daemon=True,
            ).start()

        logger.info(
            f"聚影签到插件初始化完成，启用状态: {self._enabled}，"
            f"模式: {self._mode}，周期: {self._cron}"
        )

    def __sync_config(self) -> None:
        """把内存态回写到配置（清除一次性开关）。"""
        self.update_config(
            {
                "enabled": self._enabled,
                "notify": self._notify,
                "onlyonce": False,
                "cron": self._cron,
                "mode": self._mode,
                "base_url": self._base_url,
                "username": self._username,
                "password": self._password,
                "use_proxy": self._use_proxy,
                "auto_retry": self._auto_retry,
                "retry_count": self._retry_count,
                "clear": False,
            }
        )

    def get_state(self) -> bool:
        return self._enabled

    # -------------------------------------------------------------- 调度

    def _retry_slots(self) -> List[Tuple[int, int]]:
        """在 9-23 点内按当天日期均匀抽样出重试时刻，同一天内保持稳定。"""
        count = max(1, min(int(self._retry_count or 1), 10))
        seed = int(datetime.now().strftime("%Y%m%d"))
        rng = random.Random(seed)
        span = (self.RETRY_END_HOUR - self.RETRY_START_HOUR) * 60
        step = span / (count + 1)
        slots: List[Tuple[int, int]] = []
        for index in range(count):
            center = self.RETRY_START_HOUR * 60 + step * (index + 1)
            jitter = rng.uniform(-step / 3, step / 3)
            minutes = int(min(max(center + jitter, 0), 23 * 60 + 59))
            slots.append((minutes // 60, minutes % 60))
        return slots

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled or not self._username or not self._password:
            return []
        services: List[Dict[str, Any]] = []
        try:
            services.append(
                {
                    "id": "JuyingSignin",
                    "name": "聚影签到",
                    "trigger": CronTrigger.from_crontab(self._cron),
                    "func": functools.partial(self.__run, trigger="scheduled", retry=False),
                    "kwargs": {},
                }
            )
        except Exception as error:
            logger.error(f"聚影签到：cron 表达式无效（{self._cron}）：{error}")
            return []
        if self._auto_retry:
            for index, (hour, minute) in enumerate(self._retry_slots(), start=1):
                services.append(
                    {
                        "id": f"JuyingSignin_Retry{index}",
                        "name": f"聚影签到重试 {index}",
                        "trigger": CronTrigger(hour=hour, minute=minute),
                        "func": functools.partial(
                            self.__run, trigger="retry", retry=True
                        ),
                        "kwargs": {},
                    }
                )
        return services

    def stop_service(self):
        """本插件不自持调度器，定时任务全部交给宿主接管。"""

    # -------------------------------------------------------------- 命令 / API

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/juying_sign",
                "event": EventType.PluginAction,
                "desc": "执行聚影签到",
                "category": "站点",
                "data": {"action": "juying_signin_run"},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/checkin",
                "endpoint": self.__checkin_api,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即执行签到（可传 mode=normal|lucky）",
            },
            {
                "path": "/history",
                "endpoint": self.__history_api,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取签到历史",
            },
        ]

    def __checkin_api(
        self,
        mode: Optional[Any] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """立即签到：兼容查询参数 ``?mode=`` 与 JSON body 两种传参方式。"""
        if self._lock.locked():
            return {"success": False, "message": "已有签到任务正在运行"}
        request = payload if isinstance(payload, dict) else {}
        if isinstance(mode, dict):
            request, mode = mode, mode.get("mode")
        resolved = str(request.get("mode") or mode or self._mode).strip().lower()
        if resolved not in {"normal", "lucky"}:
            return {"success": False, "message": "签到模式无效"}
        mode = resolved
        threading.Thread(
            target=self.__run,
            kwargs={"trigger": "manual", "retry": False, "mode": mode},
            daemon=True,
        ).start()
        return {"success": True, "message": "签到任务已启动"}

    def __history_api(self) -> Dict[str, Any]:
        history = self.get_data(self.HISTORY_KEY)
        if not isinstance(history, list):
            history = []
        return {"success": True, "data": history}

    @eventmanager.register(EventType.PluginAction)
    def handle_plugin_action(self, event: Event):
        if not event or not event.event_data:
            return
        if event.event_data.get("action") != "juying_signin_run":
            return
        if self._lock.locked():
            self.__notify("【聚影签到】", "已有签到任务正在运行，请等待完成")
            return
        threading.Thread(
            target=self.__run,
            kwargs={"trigger": "manual", "retry": False},
            daemon=True,
        ).start()

    # -------------------------------------------------------------- 表单

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        try:
            return self.__build_form()
        except Exception as error:
            logger.error(f"聚影签到：生成配置表单失败：{error}")
            logger.error(traceback.format_exc())
            return (
                [
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "error",
                            "variant": "tonal",
                            "text": f"配置表单生成失败：{error}",
                        },
                    }
                ],
                self.__default_config(),
            )

    def __default_config(self) -> Dict[str, Any]:
        return {
            "enabled": False,
            "notify": True,
            "onlyonce": False,
            "cron": self.DEFAULT_CRON,
            "mode": "normal",
            "base_url": JuyingClient.BASE_URL,
            "username": "",
            "password": "",
            "use_proxy": True,
            "auto_retry": False,
            "retry_count": 2,
            "clear": False,
        }

    # -- 表单构件：与 MoviePilot 主流插件的 Vuetify JSON 排版保持一致 --

    @staticmethod
    def __col(children: List[dict], **props: Any) -> dict:
        """生成栅格列，默认整行。"""
        return {"component": "VCol", "props": props or {"cols": 12}, "content": children}

    @staticmethod
    def __field(component: str, model: str, **props: Any) -> dict:
        """生成受 v-model 绑定的表单控件。"""
        payload = {"model": model, **props}
        return {"component": component, "props": payload}

    @staticmethod
    def __group(title: str, icon: str, children: List[dict]) -> dict:
        """生成一块配置分组卡片：标题 + 内容。"""
        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-4"},
            "content": [
                {
                    "component": "VCardItem",
                    "props": {"prepend-icon": icon},
                    "content": [
                        {
                            "component": "VCardTitle",
                            "props": {"class": "text-subtitle-1 font-weight-medium"},
                            "text": title,
                        }
                    ],
                },
                {"component": "VCardText", "content": children},
            ],
        }

    @staticmethod
    def __hint(text: str) -> dict:
        """生成分组内的说明条：统一 info + tonal，单段不超过三行。"""
        return {
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "density": "comfortable"},
            "content": [{"component": "div", "props": {"class": "text-body-2"}, "text": text}],
        }

    def __build_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        run_settings = [
            self.__hint(
                "启用后按执行周期自动签到；未填写账号密码时不会注册定时任务，"
                "避免空跑失败。"
            ),
            {
                "component": "VRow",
                "content": [
                    self.__col(
                        [self.__field("VSwitch", "enabled", label="启用插件", color="primary")],
                        cols=12, md=4,
                    ),
                    self.__col(
                        [self.__field("VSwitch", "onlyonce", label="立即运行一次", color="warning")],
                        cols=12, md=4,
                    ),
                    self.__col(
                        [self.__field("VSwitch", "clear", label="清空签到记录", color="error")],
                        cols=12, md=4,
                    ),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    self.__col(
                        [
                            self.__field(
                                "VCronField", "cron",
                                label="执行周期",
                                placeholder=self.DEFAULT_CRON,
                                hint="默认每天 08:00 执行一次",
                                **{"persistent-hint": True},
                            )
                        ],
                        cols=12, md=6,
                    ),
                    self.__col(
                        [
                            self.__field(
                                "VSelect", "mode",
                                label="签到模式",
                                items=[
                                    {"title": "普通签到", "value": "normal"},
                                    {"title": "幸运签到", "value": "lucky"},
                                ],
                                hint="当日二选一且不可反悔，切换前请确认",
                                **{"persistent-hint": True},
                            )
                        ],
                        cols=12, md=6,
                    ),
                ],
            },
        ]

        account_settings = [
            self.__hint("使用聚影网页（jying.top）的登录账号，插件通过官方 App 接口登录。"),
            {
                "component": "VRow",
                "content": [
                    self.__col(
                        [
                            self.__field(
                                "VTextField", "username",
                                label="登录账号",
                                placeholder="用户名或邮箱",
                                **{"prepend-inner-icon": "mdi-account"},
                            )
                        ],
                        cols=12, md=6,
                    ),
                    self.__col(
                        [
                            self.__field(
                                "VTextField", "password",
                                label="登录密码",
                                type="password",
                                **{"prepend-inner-icon": "mdi-lock"},
                            )
                        ],
                        cols=12, md=6,
                    ),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    self.__col(
                        [
                            self.__field(
                                "VTextField", "base_url",
                                label="服务地址",
                                placeholder=JuyingClient.BASE_URL,
                                hint="站点换域名时才需修改",
                                **{"persistent-hint": True, "prepend-inner-icon": "mdi-web"},
                            )
                        ],
                        cols=12, md=6,
                    ),
                    self.__col(
                        [
                            self.__field(
                                "VSwitch", "use_proxy",
                                label="使用系统代理",
                                color="primary",
                                hint="聚影可直连，仅部署环境访问不通时开启",
                                **{"persistent-hint": True},
                            )
                        ],
                        cols=12, md=6,
                    ),
                ],
            },
        ]

        notify_settings = [
            self.__hint("签到结果按宿主通知渠道推送；失败重试只补跑当天未成功的记录。"),
            {
                "component": "VRow",
                "content": [
                    self.__col(
                        [self.__field("VSwitch", "notify", label="发送通知", color="primary")],
                        cols=12, md=4,
                    ),
                    self.__col(
                        [self.__field("VSwitch", "auto_retry", label="失败自动重试", color="primary")],
                        cols=12, md=4,
                    ),
                    self.__col(
                        [
                            self.__field(
                                "VTextField", "retry_count",
                                label="自动重试次数",
                                type="number", min=1, max=10, suffix="次",
                                hint="9-23 点内随机时刻重试",
                                **{"persistent-hint": True},
                            )
                        ],
                        cols=12, md=4,
                    ),
                ],
            },
        ]

        usage = [
            self.__hint(
                "普通签到与幸运签到每日二选一：幸运签到最高 +50、最多 -5，选定当天不可更改。"
            ),
            self.__hint(
                "签到成功后会顺带领取当日「签到幸运奖池」（免费一次），已领取则自动跳过。"
            ),
            self.__hint(
                "登录令牌会持久化，失效时自动重登一次；也可在消息渠道发送 /juying_sign 立即执行。"
            ),
        ]

        return [
            {
                "component": "VForm",
                "content": [
                    self.__group("运行设置", "mdi-cog-outline", run_settings),
                    self.__group("账号与接口", "mdi-account-key-outline", account_settings),
                    self.__group("通知与重试", "mdi-bell-outline", notify_settings),
                    self.__group("使用说明", "mdi-information-outline", usage),
                ],
            }
        ], self.__default_config()

    # -------------------------------------------------------------- 详情页

    def get_page(self) -> List[dict]:
        try:
            return self.__build_page()
        except Exception as error:
            logger.error(f"聚影签到：生成数据页面失败：{error}")
            logger.error(traceback.format_exc())
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "error",
                        "variant": "tonal",
                        "text": f"数据页面生成失败：{error}",
                    },
                }
            ]

    # -- 页面构件 --

    @staticmethod
    def __stat_card(
        label: str,
        value: str,
        subtitle: str,
        icon: str,
        color: str,
        chip_text: str = "",
        chip_color: str = "",
    ) -> dict:
        """统计卡：VAvatar 图标 + 指标名 + 上次值 + 右侧状态 VChip。"""
        head: List[dict] = [
            {
                "component": "VAvatar",
                "props": {"size": 40, "color": color, "variant": "tonal"},
                "content": [{"component": "VIcon", "props": {"icon": icon, "size": 22}}],
            },
            {
                "component": "div",
                "props": {"class": "ms-3"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "text-caption text-medium-emphasis"},
                        "text": label,
                    },
                    {
                        "component": "div",
                        "props": {"class": "text-h6 font-weight-medium"},
                        "text": value,
                    },
                ],
            },
        ]
        tail: List[dict] = []
        if chip_text:
            tail.append({
                "component": "VChip",
                "props": {
                    "size": "small",
                    "variant": "tonal",
                    "color": chip_color or color,
                },
                "text": chip_text,
            })
        return {
            "component": "VCol",
            "props": {"cols": 12, "sm": 6, "md": 3},
            "content": [{
                "component": "VCard",
                "props": {"variant": "tonal", "class": "h-100"},
                "content": [{
                    "component": "VCardItem",
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "d-flex align-center w-100"},
                            "content": [
                                *head,
                                {"component": "div", "props": {"class": "flex-grow-1"}},
                                *tail,
                            ],
                        },
                        {
                            "component": "div",
                            "props": {"class": "text-caption text-medium-emphasis mt-3"},
                            "text": subtitle,
                        },
                    ],
                }],
            }],
        }

    @staticmethod
    def __empty_state() -> dict:
        """空态：居中图标 + 标题 + 引导文案。"""
        return {
            "component": "VCard",
            "props": {"variant": "outlined"},
            "content": [{
                "component": "VCardText",
                "props": {"class": "text-center py-10"},
                "content": [
                    {
                        "component": "VIcon",
                        "props": {
                            "icon": "mdi-calendar-blank-outline",
                            "size": 56,
                            "class": "text-medium-emphasis mb-3",
                        },
                    },
                    {
                        "component": "div",
                        "props": {"class": "text-subtitle-1 font-weight-medium"},
                        "text": "暂无签到记录",
                    },
                    {
                        "component": "div",
                        "props": {"class": "text-body-2 text-medium-emphasis mt-2"},
                        "text": "在配置页勾选「立即运行一次」并保存，或等待定时任务执行。",
                    },
                ],
            }],
        }

    def __history_row(self, record: Dict[str, Any]) -> dict:
        """历史单行：时间 + 模式 + 结果徽标 + 积分变化 + 摘要。"""
        success = bool(record.get("success"))
        already = bool(record.get("already"))
        mode_label = {"normal": "普通签到", "lucky": "幸运签到"}.get(
            str(record.get("mode") or ""), "签到"
        )
        if already:
            status_text, status_color, icon = "已签到", "info", "mdi-check-circle-outline"
        elif success:
            status_text, status_color, icon = "成功", "success", "mdi-check-circle"
        else:
            status_text, status_color, icon = "失败", "error", "mdi-alert-circle"
        change_text = self.__signed(record.get("points_change"))
        try:
            change_value = int(record.get("points_change") or 0)
        except (TypeError, ValueError):
            change_value = 0
        change_color = "success" if change_value > 0 else ("error" if change_value < 0 else "default")

        return {
            "component": "VListItem",
            "props": {"class": "px-0"},
            "content": [{
                "component": "div",
                "props": {"class": "d-flex align-center w-100 py-1"},
                "content": [
                    {
                        "component": "VIcon",
                        "props": {"icon": icon, "size": 20, "color": status_color, "class": "me-3"},
                    },
                    {
                        "component": "div",
                        "props": {"class": "flex-grow-1"},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2"},
                                "text": f"{record.get('time') or '-'} · {mode_label}",
                            },
                            {
                                "component": "div",
                                "props": {"class": "text-caption text-medium-emphasis"},
                                "text": str(record.get("message") or "-"),
                            },
                        ],
                    },
                    {
                        "component": "VChip",
                        "props": {"size": "x-small", "variant": "tonal", "color": status_color, "class": "me-2"},
                        "text": status_text,
                    },
                    {
                        "component": "VChip",
                        "props": {"size": "x-small", "variant": "outlined", "color": change_color},
                        "text": change_text,
                    },
                ],
            }],
        }

    def __build_page(self) -> List[dict]:
        history = self.get_data(self.HISTORY_KEY)
        history = [item for item in history if isinstance(item, dict)] if isinstance(history, list) else []
        last = history[0] if history else None
        last_run = str(self.get_data("lastrun") or "尚未执行")

        if not last:
            state_chip, state_color = "未运行", "default"
        elif last.get("already"):
            state_chip, state_color = "今日已签到", "info"
        elif last.get("success"):
            state_chip, state_color = "签到成功", "success"
        else:
            state_chip, state_color = "签到失败", "error"

        points_after = last.get("points_after") if last else "-"
        points_before = last.get("points_before") if last else None
        change = last.get("points_change") if last else None
        signin_days = last.get("signin_days") if last else "-"
        mode_label = {"normal": "普通签到", "lucky": "幸运签到"}.get(
            str((last or {}).get("mode") or self._mode),
            {"normal": "普通签到", "lucky": "幸运签到"}.get(self._mode, "普通签到"),
        )

        stat_cards = [
            self.__stat_card(
                label="今日状态",
                value=state_chip,
                subtitle=f"最近执行 {last_run}",
                icon="mdi-calendar-check-outline",
                color=state_color if state_color != "default" else "primary",
                chip_text=str((last or {}).get("status") or "未运行"),
                chip_color=state_color,
            ),
            self.__stat_card(
                label="当前积分",
                value=str(points_after),
                subtitle=(
                    f"上次 {points_before} → {points_after}"
                    if points_before is not None and change is not None
                    else "签到后余额"
                ),
                icon="mdi-coin-outline",
                color="amber",
                chip_text=self.__signed(change) if change is not None else "",
                chip_color="success" if (change or 0) > 0 else ("error" if (change or 0) < 0 else "default"),
            ),
            self.__stat_card(
                label="累计签到",
                value=f"{signin_days} 天" if signin_days not in (None, "-") else "-",
                subtitle="站点累计连续签到天数",
                icon="mdi-calendar-month-outline",
                color="info",
            ),
            self.__stat_card(
                label="执行周期",
                value=str(self._cron),
                subtitle="下次触发由宿主调度器决定",
                icon="mdi-clock-outline",
                color="primary",
                chip_text=mode_label,
                chip_color="primary",
            ),
        ]

        # 最近一次执行摘要：失败时直接给错误提示，成功时给收益与奖池信息
        latest_content: List[dict] = []
        if last:
            bonus = last.get("bonus") if isinstance(last.get("bonus"), dict) else {}
            detail_lines = [
                f"结果：{last.get('status') or '-'}",
                f"积分：{last.get('points_before')} → {last.get('points_after')}"
                f"（{self.__signed(last.get('points_change'))}）",
            ]
            if bonus.get("success"):
                detail_lines.append(f"签到奖池：+{int(bonus.get('award_points') or 0)} 积分")
            if last.get("signin_days"):
                detail_lines.append(f"累计签到：{last.get('signin_days')} 天")
            latest_content.append({
                "component": "div",
                "props": {"class": "text-body-2"},
                "text": str(last.get("message") or "-"),
            })
            latest_content.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis mt-2"},
                "text": " · ".join(detail_lines),
            })
            if not last.get("success"):
                latest_content.append({
                    "component": "VAlert",
                    "props": {
                        "type": "error",
                        "variant": "tonal",
                        "density": "compact",
                        "class": "mt-3",
                        "title": "本次执行失败",
                        "text": str(last.get("message") or "请检查账号凭据或站点可用性")[:300],
                    },
                })

        latest_card = {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-4"},
            "content": [
                {
                    "component": "VCardItem",
                    "content": [{
                        "component": "div",
                        "props": {"class": "d-flex align-center w-100"},
                        "content": [
                            {
                                "component": "VCardTitle",
                                "props": {"class": "text-subtitle-1 font-weight-medium"},
                                "text": "最近执行",
                            },
                            {"component": "div", "props": {"class": "flex-grow-1"}},
                            {
                                "component": "VChip",
                                "props": {"size": "small", "variant": "tonal", "color": state_color},
                                "text": state_chip,
                            },
                        ],
                    }],
                },
                {
                    "component": "VCardText",
                    "content": latest_content or [{
                        "component": "div",
                        "props": {"class": "text-body-2 text-medium-emphasis"},
                        "text": "还没有执行记录。",
                    }],
                },
            ],
        }

        history_card = {
            "component": "VCard",
            "props": {"variant": "outlined"},
            "content": [
                {
                    "component": "VCardItem",
                    "content": [{
                        "component": "div",
                        "props": {"class": "d-flex align-center w-100"},
                        "content": [
                            {
                                "component": "VCardTitle",
                                "props": {"class": "text-subtitle-1 font-weight-medium"},
                                "text": "签到历史",
                            },
                            {"component": "div", "props": {"class": "flex-grow-1"}},
                            {
                                "component": "VChip",
                                "props": {"size": "small", "variant": "outlined"},
                                "text": f"共 {len(history)} 条",
                            },
                        ],
                    }],
                },
                {
                    "component": "VCardText",
                    "props": {"class": "pt-0"},
                    "content": [
                        {
                            "component": "VList",
                            "props": {"density": "compact"},
                            "content": [self.__history_row(item) for item in history[:30]],
                        }
                    ] if history else [],
                },
            ],
        }

        page: List[dict] = [
            {
                "component": "VRow",
                "props": {"class": "mb-2"},
                "content": stat_cards,
            },
            latest_card,
        ]
        page.append(history_card if history else self.__empty_state())
        return page

    @staticmethod
    def __signed(value: Any) -> str:
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            return "-"
        return f"{number:+d}" if number else "0"

    # -------------------------------------------------------------- 核心流程

    def __build_client(self) -> JuyingClient:
        return JuyingClient(
            username=self._username,
            password=self._password,
            base_url=self._base_url,
            proxy=(settings.PROXY or None) if self._use_proxy else None,
            request_timeout=30,
            request_interval=1.0,
            load_session=lambda: self.get_data(self.SESSION_KEY),
            save_session=lambda data: self.save_data(self.SESSION_KEY, data),
        )

    def __notify(self, title: str, text: str) -> None:
        """发送通知；宿主通知渠道异常不得影响签到结果与记录。"""
        if not self._notify:
            return
        try:
            self.post_message(mtype=SITE_MESSAGE, title=title, text=text)
        except Exception as error:
            logger.warning(f"聚影签到：通知发送失败（不影响签到结果）：{error}")

    def __run(
        self,
        trigger: str = "scheduled",
        retry: bool = False,
        mode: Optional[str] = None,
    ) -> None:
        """执行一轮签到；手动与定时共用一个执行入口。"""
        if not self._lock.acquire(blocking=False):
            logger.warning("聚影签到：已有任务运行，跳过本次")
            return
        result: Dict[str, Any] = {}
        try:
            if retry and self.__signed_today():
                logger.info("聚影签到：今日已签到成功，跳过重试")
                return
            if not self._username or not self._password:
                logger.error("聚影签到：账号或密码未配置")
                self.__save_record(
                    {
                        "success": False,
                        "already": False,
                        "status": "未配置账号",
                        "message": "请在插件配置中填写聚影账号与密码",
                        "mode": mode or self._mode,
                        "trigger": trigger,
                    }
                )
                self.__notify("【聚影签到】未配置账号", "请在插件配置中填写聚影账号与密码")
                return

            logger.info(f"聚影签到：开始执行（触发方式 {trigger}，重试 {retry}）")
            client = self.__build_client()
            try:
                result = client.checkin(mode or self._mode)
            finally:
                client.close()

            self.__save_record(
                {
                    "success": bool(result.get("success")),
                    "already": bool(result.get("already_checked_in")),
                    "status": str(result.get("status") or ""),
                    "message": str(result.get("message") or ""),
                    "mode": str(result.get("mode") or self._mode),
                    "signin_points": result.get("signin_points"),
                    "points_before": result.get("points_before"),
                    "points_after": result.get("points_after"),
                    "points_change": result.get("points_change"),
                    "signin_days": result.get("signin_days"),
                    "bonus": result.get("bonus"),
                    "username": result.get("username"),
                    "trigger": trigger,
                }
            )
            logger.info(
                f"聚影签到：{result.get('status')}｜{result.get('message')}"
                f"（积分 {result.get('points_before')} → {result.get('points_after')}）"
            )
            self.__notify(f"【聚影签到】{result.get('status') or '执行完成'}", self.__notification_text(result, trigger))
        except JuyingError as error:
            logger.error(f"聚影签到：执行失败（{error.code}）：{error}")
            self.__save_record(
                {
                    "success": False,
                    "already": False,
                    "status": "签到失败",
                    "message": str(error),
                    "mode": mode or self._mode,
                    "error_code": error.code,
                    "trigger": trigger,
                }
            )
            self.__notify("【聚影签到】签到失败", str(error)[:500])
        except Exception as error:
            logger.error(f"聚影签到：执行异常：{error}")
            logger.error(traceback.format_exc())
            self.__save_record(
                {
                    "success": False,
                    "already": False,
                    "status": "执行异常",
                    "message": str(error),
                    "mode": mode or self._mode,
                    "error_code": "unexpected",
                    "trigger": trigger,
                }
            )
            self.__notify("【聚影签到】执行异常", str(error)[:500])
        finally:
            self.save_data("lastrun", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self._lock.release()

    @staticmethod
    def __notification_text(result: Dict[str, Any], trigger: str) -> str:
        lines = [
            f"模式：{'幸运签到' if result.get('mode') == 'lucky' else '普通签到'}",
            f"结果：{result.get('status') or '-'}",
            f"积分：{result.get('points_before')} → {result.get('points_after')}"
            f"（{int(result.get('points_change') or 0):+d}）",
        ]
        bonus = result.get("bonus") if isinstance(result.get("bonus"), dict) else {}
        if bonus.get("success"):
            lines.append(f"签到奖池：+{int(bonus.get('award_points') or 0)} 积分")
        elif bonus.get("message") and not bonus.get("skipped"):
            lines.append(f"签到奖池：未领取（{bonus.get('message')}）")
        if result.get("signin_days"):
            lines.append(f"累计签到：{result.get('signin_days')} 天")
        if trigger == "retry":
            lines.append("（本次为重试）")
        return "\n".join(lines)

    def __signed_today(self) -> bool:
        """当天是否已有成功记录，供重试跳过判断。"""
        history = self.get_data(self.HISTORY_KEY)
        if not isinstance(history, list) or not history:
            return False
        today = datetime.now().strftime("%Y-%m-%d")
        for record in history:
            if not isinstance(record, dict):
                continue
            if str(record.get("time") or "").startswith(today) and record.get("success"):
                return True
        return False

    def __save_record(self, record: Dict[str, Any]) -> None:
        history = self.get_data(self.HISTORY_KEY)
        if not isinstance(history, list):
            history = []
        entry = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **record}
        history.insert(0, entry)
        self.save_data(self.HISTORY_KEY, history[: self.MAX_HISTORY])
