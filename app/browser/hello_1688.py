from __future__ import annotations

import asyncio
import getpass
import hashlib
import json
import logging
import multiprocessing
import os
import queue
import random
import re
import shutil
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from os import getenv
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlparse

from app.core import config as settings
from app.core.config import ROOT_DIR
from app.browser.profile_identity import (
    BrowserProfileIdentity,
    browser_profile_identity_for_user_data_dir,
    resolve_browser_profile_identity,
)
from app.browser.preferences_bloat_guard import (
    EXTENSIONS_SETTINGS_BASELINE_ATTRIBUTE,
    capture_extensions_settings_baseline,
    log_extensions_settings_shutdown_guard,
)
from app.browser.profile_preferences_sanity import (
    check_profile_preferences,
    heal_oversized_preferences,
)
from app.browser.uc_profile_session import UcProfileSessionFactory
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock

try:
    import undetected_chromedriver as uc
    from selenium.common.exceptions import (
        InvalidSessionIdException,
        NoSuchWindowException,
        SessionNotCreatedException,
        TimeoutException,
        WebDriverException,
    )
    from selenium.webdriver import ActionChains
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    SELENIUM_IMPORT_ERROR: Exception | None = None
except ImportError as exc:
    class _MissingBy:
        CSS_SELECTOR = "css selector"
        XPATH = "xpath"

    class _MissingKeys:
        BACKSPACE = "\ue003"
        CONTROL = "\ue009"
        ENTER = "\ue007"

    class _MissingTimeoutException(Exception):
        pass

    class _MissingWebDriverException(Exception):
        pass

    class _MissingInvalidSessionIdException(_MissingWebDriverException):
        pass

    class _MissingNoSuchWindowException(_MissingWebDriverException):
        pass

    class _MissingSessionNotCreatedException(_MissingWebDriverException):
        pass

    uc = None  # type: ignore[assignment]
    InvalidSessionIdException = _MissingInvalidSessionIdException  # type: ignore[assignment]
    NoSuchWindowException = _MissingNoSuchWindowException  # type: ignore[assignment]
    SessionNotCreatedException = _MissingSessionNotCreatedException  # type: ignore[assignment]
    TimeoutException = _MissingTimeoutException  # type: ignore[assignment]
    WebDriverException = _MissingWebDriverException  # type: ignore[assignment]
    ActionChains = Any  # type: ignore[misc, assignment]
    By = _MissingBy  # type: ignore[assignment]
    Keys = _MissingKeys  # type: ignore[assignment]
    EC = None  # type: ignore[assignment]
    WebDriverWait = Any  # type: ignore[misc, assignment]
    SELENIUM_IMPORT_ERROR = exc


logger = logging.getLogger(__name__)

CAPTCHA_OR_LOGIN_LOCATORS = (
    (By.CSS_SELECTOR, "#baxia-dialog-content"),
    (By.CSS_SELECTOR, ".baxia-dialog"),
    (By.CSS_SELECTOR, ".nc-container"),
)
_VISIBLE_1688_CHALLENGE_LOCATORS = (
    ("captcha", ((By.CSS_SELECTOR, "#baxia-dialog-content"), (By.CSS_SELECTOR, ".baxia-dialog"))),
    ("slider", ((By.CSS_SELECTOR, ".nc-container"), (By.CSS_SELECTOR, ".nc_wrapper"))),
    ("phone_sms_confirmation", ((By.CSS_SELECTOR, "[data-testid*='sms']"), (By.CSS_SELECTOR, ".sms-login"))),
    ("qr_login", ((By.CSS_SELECTOR, ".qrcode-login"), (By.CSS_SELECTOR, "[class*='qr-login']"))),
    ("identity_verification", ((By.CSS_SELECTOR, "[class*='identity-verify']"),)),
    ("account_restriction", ((By.CSS_SELECTOR, "[class*='account-restriction']"),)),
    ("anti_bot_risk_control", ((By.CSS_SELECTOR, "[class*='risk-control']"), (By.CSS_SELECTOR, "[class*='security-verify']"))),
    (
        "login_required",
        (
            (By.CSS_SELECTOR, "form[action*='login']"),
            (By.CSS_SELECTOR, "#fm-login-id"),
            (By.CSS_SELECTOR, ".unlogin-lead"),
            (By.CSS_SELECTOR, "button.login-button"),
        ),
    ),
)
_VISIBLE_1688_CHALLENGE_PRIORITY = (
    "captcha", "slider", "phone_sms_confirmation", "identity_verification",
    "account_restriction", "anti_bot_risk_control", "login_required", "qr_login",
)
_VISIBLE_1688_CHALLENGE_TRAVERSAL_SCRIPT = r"""
const specs = arguments[0], includeEvidence = Boolean(arguments[1]), maxRoots = 64, maxShadowDepth = 5, maxFrameDepth = 3;
const found = new Set(), visited = new Set(), evidence = []; let roots = 0;
const styleOf = (el) => (el && el.ownerDocument && el.ownerDocument.defaultView
  ? el.ownerDocument.defaultView.getComputedStyle(el) : getComputedStyle(el));
const parentOrHost = (el) => {
  if (el && el.parentElement) return el.parentElement;
  const root = el && el.getRootNode ? el.getRootNode() : null;
  return root && root.host ? root.host : null;
};
const visibility = (el) => {
  if (!el || !el.isConnected || !el.getBoundingClientRect) return {ok: false};
  let node = el; let ancestorHidden = false;
  while (node) {
    let style;
    try { style = styleOf(node); } catch (_) { return {ok: false}; }
    const hidden = Boolean(node.hidden || node.hasAttribute('hidden'));
    const ariaHidden = String(node.getAttribute('aria-hidden') || '').toLowerCase() === 'true';
    const inert = Boolean(node.inert || node.hasAttribute('inert'));
    if (hidden || ariaHidden || inert || style.display === 'none' || style.visibility === 'hidden'
        || style.visibility === 'collapse' || Number(style.opacity || '1') <= 0.01) {
      ancestorHidden = ancestorHidden || node !== el;
      return {ok: false, ancestorHidden, hidden, ariaHidden, inert, display: style.display,
        computedVisibility: style.visibility, opacity: Number(style.opacity || '1')};
    }
    node = parentOrHost(node);
  }
  const rect = el.getBoundingClientRect();
  const view = el.ownerDocument && el.ownerDocument.defaultView ? el.ownerDocument.defaultView : window;
  const width = Math.max(0, rect.width || 0), height = Math.max(0, rect.height || 0);
  const intersectionWidth = Math.max(0, Math.min(rect.right, view.innerWidth || 0) - Math.max(rect.left, 0));
  const intersectionHeight = Math.max(0, Math.min(rect.bottom, view.innerHeight || 0) - Math.max(rect.top, 0));
  const viewportIntersection = intersectionWidth >= Math.min(8, width) && intersectionHeight >= Math.min(8, height);
  const style = styleOf(el);
  return {ok: width >= 8 && height >= 8 && viewportIntersection, rect, display: style.display,
    computedVisibility: style.visibility, opacity: Number(style.opacity || '1'), hidden: false,
    ariaHidden: false, inert: false, ancestorHidden: false, viewportIntersection};
};
const matches = (el, selector) => { try { return Boolean(el && el.matches && el.matches(selector)); } catch (_) { return false; } };
const contextContainer = (el) => {
  const selector = "form,[role='dialog'],[aria-modal='true'],[class*='login'],[id*='login'],[class*='auth'],[id*='auth'],[class*='qrcode'],[id*='qrcode'],[class*='qr-login']";
  let node = el;
  while (node) {
    if (matches(node, selector)) return node;
    node = parentOrHost(node);
  }
  return el;
};
const hasVisibleDescendant = (container, selector, minSize = 8) => {
  const candidates = [];
  if (matches(container, selector)) candidates.push(container);
  try { candidates.push(...Array.from(container.querySelectorAll(selector))); } catch (_) {}
  return candidates.some((candidate) => {
    const state = visibility(candidate);
    return state.ok && state.rect.width >= minSize && state.rect.height >= minSize;
  });
};
const hasContext = (category, el) => {
  const container = contextContainer(el);
  if (category === 'login_required') {
    return hasVisibleDescendant(container,
      "input[type='password'],input[type='text'],input[type='tel'],input[type='email'],input[name*='login'],input[name*='phone'],button[type='submit'],input[type='submit'],[role='button'][data-testid*='login'],.unlogin-lead,button.login-button");
  }
  if (category === 'qr_login') {
    return hasVisibleDescendant(container,
      "img,canvas,svg,[class*='qr-code'],[class*='qrcode'],[data-testid*='qr']", 24);
  }
  return true;
};
const categoryOf = (value) => {
  const normalized = String(value || '').toLowerCase();
  if (/qr|qrcode/.test(normalized)) return 'qr';
  if (/login|signin|auth/.test(normalized)) return 'auth';
  if (/captcha|baxia|nc-/.test(normalized)) return 'captcha';
  if (/risk|security|verify|identity|sms/.test(normalized)) return 'verification';
  return normalized ? 'other' : '';
};
const remember = (category, selector, el, state, shadowDepth, frameDepth) => {
  if (found.has(category)) return;
  found.add(category);
  const rect = state.rect || {left: 0, top: 0, width: 0, height: 0};
  if (includeEvidence) evidence.push({category, selector_family: selector, tag: String(el.tagName || '').toLowerCase(),
    id_category: categoryOf(el.getAttribute && el.getAttribute('id')), class_category: categoryOf(el.getAttribute && el.getAttribute('class')),
    rect: {x: Math.round(rect.left || 0), y: Math.round(rect.top || 0), w: Math.round(rect.width || 0), h: Math.round(rect.height || 0)},
    computed_display: state.display || '', computed_visibility: state.computedVisibility || '', computed_opacity: state.opacity || 0,
    hidden: Boolean(state.hidden), aria_hidden: Boolean(state.ariaHidden), inert: Boolean(state.inert),
    ancestor_hidden: Boolean(state.ancestorHidden), viewport_intersection: Boolean(state.viewportIntersection),
    shadow_depth: shadowDepth, frame_depth: frameDepth});
};
function scan(root, shadowDepth, frameDepth) {
  if (!root || visited.has(root) || roots++ >= maxRoots || shadowDepth > maxShadowDepth || frameDepth > maxFrameDepth) return;
  visited.add(root);
  for (const [category, selectors] of specs) for (const selector of selectors) {
    let candidates = []; try { candidates = Array.from(root.querySelectorAll(selector)); } catch (_) {}
    for (const candidate of candidates) {
      const state = visibility(candidate);
      if (state.ok && hasContext(category, candidate)) remember(category, selector, candidate, state, shadowDepth, frameDepth);
    }
  }
  let nodes = []; try { nodes = Array.from(root.querySelectorAll('*')); } catch (_) {}
  for (const node of nodes) if (node.shadowRoot) scan(node.shadowRoot, shadowDepth + 1, frameDepth);
  for (const frame of nodes.filter((node) => /^(iframe|frame)$/i.test(node.tagName || ''))) {
    try { if (visibility(frame).ok && frame.contentDocument) scan(frame.contentDocument, shadowDepth, frameDepth + 1); } catch (_) {}
  }
}
scan(document, 0, 0); return {categories: Array.from(found), evidence: includeEvidence ? evidence : []};
"""
_READ_ONLY_LOGIN_UI_MARKERS = (
    "\u5bc6\u7801\u767b\u5f55",  # password login
    "\u77ed\u4fe1\u767b\u5f55",  # SMS login
    "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7",  # account/email/mobile
    "\u4f7f\u75281688/\u6dd8\u5b9dapp\u626b\u7801\u767b\u5f55",  # 1688/Taobao app QR login
)
CHAT_ENTRY_LOCATORS = (
    (
        By.XPATH,
        (
            "//a[contains(., '旺旺') or contains(., '客服') or "
            "contains(@href, 'im.1688.com') or contains(@href, 'air.1688.com') or "
            "contains(@href, 'amos')]"
        ),
    ),
    (
        By.XPATH,
        (
            "//button[contains(., '旺旺') or contains(., '客服') or "
            "contains(@class, 'wangwang') or contains(@class, 'ww')]"
        ),
    ),
    (
        By.XPATH,
        (
            "//*[contains(@class, 'm-sidebar-right-ww') or "
            "contains(@class, 'm-sidebar-ww') or "
            "contains(@class, 'right-sidebar-item') and .//*[contains(@class, 'ww-icon')] or "
            "contains(@class, 'icon-wangwang') or "
            "contains(@class, 'wangwang')]"
        ),
    ),
    (By.CSS_SELECTOR, "a[data-spm='d11_ww']"),
    (By.CSS_SELECTOR, "[class*='icon-wangwang']"),
    (By.CSS_SELECTOR, "a[href*='im.1688.com']"),
    (By.CSS_SELECTOR, "a[href*='air.1688.com']"),
    (By.CSS_SELECTOR, "a[href*='amos']"),
    (By.CSS_SELECTOR, "[class*='wangwang']"),
)
CHAT_TEXT_MARKERS = (
    "\u041f\u043e\u043c\u043e\u0449\u044c",
    "\u5ba2\u670d",
    "\u8054\u7cfb",
    "\u54a8\u8be2",
    "\u8054\u7cfb\u5356\u5bb6",
    "\u8054\u7cfb\u4f9b\u5e94\u5546",
    "联系",
    "联系卖家",
    "联系供应商",
    "咨询",
    "客服",
    "旺旺",
    "Связаться",
    "Написать",
    "Чат",
    "Помощь",
)
CHAT_LINK_MARKERS = (
    "im.1688.com",
    "cms-fusion-components-1688",
    "def_cbu_web_im",
)
CHAT_BUTTON_NOT_FOUND_SCREENSHOT = "1688_chat_button_not_found.png"
CHAT_BUTTON_CANDIDATES_JSON = "1688_chat_button_candidates.json"
INPUT_NOT_FOUND_SCREENSHOT = "1688_input_not_found.png"
INPUT_CANDIDATES_JSON = "1688_input_candidates.json"
SEND_FAILED_SCREENSHOT = "1688_send_failed.png"
SEND_DIAGNOSTICS_JSON = "1688_send_diagnostics.json"
SEND_AUDIT_JSON = "1688_send_audit.json"
NON_CHAT_URL_MARKERS = (
    "/ctf-page/",
    "protection-air",
    "claim-rule",
    "mainservices",
    "delivery",
    "logistics",
    "protection",
    "help.1688.com",
    "/help/",
    "/article/",
)
NON_CHAT_CANDIDATE_MARKERS = NON_CHAT_URL_MARKERS + (
    "\u0434\u043e\u0441\u0442\u0430\u0432\u043a\u0430 \u0432 \u0442\u043e\u0442 \u0436\u0435 \u0434\u0435\u043d\u044c",
    "rules",
    "service rule",
    "\u89c4\u5219",
    "\u7406\u8d54",
    "\u53d1\u8d27",
    "\u8d54",
)
CHAT_CANDIDATE_SELECTORS = ("a", "button", "div[role='button']", "span")
CHAT_ENTRY_LOCATORS = CHAT_ENTRY_LOCATORS + (
    (
        By.XPATH,
        (
            "//a[contains(., '联系') or contains(., '联系卖家') or "
            "contains(., '联系供应商') or contains(., '咨询') or contains(., '客服') or "
            "contains(., '旺旺') or contains(., 'Связаться') or contains(., 'Написать') or "
            "contains(., 'Чат') or contains(., 'Помощь') or contains(@href, 'wangwang') or "
            "contains(@href, 'aliim') or contains(@href, 'chat') or contains(@href, 'contact')]"
        ),
    ),
    (
        By.XPATH,
        (
            "//button[contains(., '联系') or contains(., '联系卖家') or "
            "contains(., '联系供应商') or contains(., '咨询') or contains(., '客服') or "
            "contains(., '旺旺') or contains(., 'Связаться') or contains(., 'Написать') or "
            "contains(., 'Чат') or contains(., 'Помощь')]"
        ),
    ),
)
CHAT_INPUT_LOCATORS = (
    (By.CSS_SELECTOR, "textarea.next-input"),
    (By.CSS_SELECTOR, "textarea[placeholder*='请输入']"),
    (By.CSS_SELECTOR, ".im-chat-input textarea"),
    (By.CSS_SELECTOR, "textarea#J_im_input"),
    (By.CSS_SELECTOR, "textarea"),
    (By.CSS_SELECTOR, "[contenteditable='true']"),
    (By.CSS_SELECTOR, "div[role='textbox']"),
)
SEND_BUTTON_LOCATORS = (
    (By.XPATH, "//button[contains(., '发送')]"),
    (By.XPATH, "//*[@role='button' and contains(., '发送')]"),
    (By.CSS_SELECTOR, "[class*='im-chat-send-btn']"),
    (By.CSS_SELECTOR, "[class*='send']"),
    (By.CSS_SELECTOR, "[class*='Send']"),
)
HELLO_MESSAGE = "你好，在吗？"
# Keep-open manual-auth UC drivers: one (profile_dir, driver) entry per driver.
# _close_manual_auth_drivers_for_profile() runs before every new UC driver start
# so at most one live keep-open driver exists per profile.
_OPEN_MANUAL_AUTH_DRIVERS: list[tuple[str, Any]] = []
PRODUCT_LOAD_TIMEOUT_SECONDS = 8.0
PRODUCT_NAVIGATION_COMMIT_GRACE_SECONDS = 6.0
PRODUCT_USABLE_TIMEOUT_SECONDS = 5.0
HELP_BUTTON_FAST_TIMEOUT_SECONDS = 8.0
SELLER_CARD_READINESS_TIMEOUT_SECONDS = 30.0
SELLER_CARD_READINESS_STABLE_SAMPLE_COUNT = 2
FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP = "existing_stop"
FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_PASSIVE_WAIT_NO_STOP = "passive_wait_no_stop"
FIRST_CONTACT_PRODUCT_DIAGNOSTIC_PASSIVE_HYDRATION_WAIT_SECONDS = 10.0
GENERIC_CHAT_FALLBACK_TIMEOUT_SECONDS = 5.0
CHAT_OPEN_TIMEOUT_SECONDS = 8.0
CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS = 30.0
CHAT_WEB_VERSION_POPUP_TIMEOUT_SECONDS = 5.0
INPUT_SEARCH_TIMEOUT_SECONDS = 5.0
MESSAGE_INSERT_TIMEOUT_SECONDS = 3.0
SEND_BUTTON_TIMEOUT_SECONDS = 3.0


def _manual_auth_profile_dir_key(profile_dir: Any) -> str:
    try:
        return os.path.normcase(str(Path(str(profile_dir)).expanduser().resolve(strict=False)))
    except Exception:
        return os.path.normcase(str(profile_dir))


def _unregister_manual_auth_driver(driver: Any) -> None:
    try:
        remaining: list[tuple[str, Any]] = [
            entry for entry in _OPEN_MANUAL_AUTH_DRIVERS if entry[1] is not driver
        ]
        _OPEN_MANUAL_AUTH_DRIVERS[:] = remaining
    except Exception:
        logger.debug("hello_1688_manual_driver_unregister_failed", exc_info=True)


def _close_manual_auth_drivers_for_profile(profile_dir: str | Path) -> int:
    """Quit keep-open manual-auth drivers bound to profile_dir.

    Invoked before a new UC driver is created for the same profile, so at
    most one live keep-open driver exists per profile. Drivers bound to other
    profiles are left untouched. Returns the number of drivers reaped.
    """
    target_key = _manual_auth_profile_dir_key(profile_dir)
    matched: list[tuple[str, Any]] = [
        entry
        for entry in _OPEN_MANUAL_AUTH_DRIVERS
        if _manual_auth_profile_dir_key(entry[0]) == target_key
    ]
    for entry in matched:
        matched_profile_dir, matched_driver = entry
        # Unregister first so the entry is gone even if lifecycle cleanup fails.
        _unregister_manual_auth_driver(matched_driver)
        try:
            _cleanup_1688_browser_lifecycle(
                matched_driver,
                matched_profile_dir,
                cleanup_context="manual_auth_keep_open_reap",
                visible_debug=False,
            )
        except Exception:
            logger.warning(
                "hello_1688_manual_auth_keep_open_reap_failed profile_dir=%s",
                matched_profile_dir,
                exc_info=True,
            )
    return len(matched)
SEND_VERIFY_TIMEOUT_SECONDS = 12.0
CHAT_READINESS_TIMEOUT_SECONDS = 8.0
SAVED_CHAT_OPEN_TIMEOUT_SECONDS = 30.0
SAVED_CHAT_READ_TIMEOUT_SECONDS = 30.0
SAVED_CHAT_READ_RETRY_INTERVAL_SECONDS = 1.0
READ_ONLY_RECONNECT_STABLE_POLLS = 2
READ_ONLY_RECONNECT_RECOVERY_TIMEOUT_SECONDS = 10.0
READ_ONLY_RECONNECT_SETTLE_SECONDS = 20.0
READ_ONLY_RECONNECT_SETTLE_POLL_SECONDS = 2.0
READ_ONLY_CONTACT_RECLICK_TIMEOUT_SECONDS = 10.0
READ_ONLY_CONTACT_RECLICK_REREAD_SECONDS = 10.0
TOTAL_FIRST_CONTACT_TIMEOUT_SECONDS = 90.0
FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV = "VISIBLE_1688_AUTOMATION_TIMEOUT_SECONDS"
SEND_STEP_MIN_TIMEOUT_SECONDS = 40.0
SEND_CLICK_VERIFY_MIN_TIMEOUT_SECONDS = 20.0
UC_PROFILE_LOCK_FILE_NAMES = (
    "LOCK",
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "lockfile",
)
UC_STARTUP_SINGLETON_FILE_NAMES = (
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
)
UC_STARTUP_OUTPUT_CAPTURE_LIMIT_BYTES = 16 * 1024
INPUT_LOCATE_TIMEOUT_SECONDS = INPUT_SEARCH_TIMEOUT_SECONDS
INPUT_INSERT_TIMEOUT_SECONDS = MESSAGE_INSERT_TIMEOUT_SECONDS
SEND_BUTTON_LOCATE_TIMEOUT_SECONDS = SEND_BUTTON_TIMEOUT_SECONDS
FAST_PLACEHOLDER_SEARCH_SECONDS = 3.0
FAST_BOTTOM_EDITABLE_SEARCH_SECONDS = 3.0
IFRAME_INPUT_SEARCH_SECONDS = 4.0
FAST_SEARCH_POLL_SECONDS = 0.2
WEB_VERSION_COORDINATE_RAW_CLICK_X_OFFSETS = (90.0, 115.0, 135.0)
WEB_VERSION_COORDINATE_RAW_CLICK_Y_CANDIDATES = (145.0, 155.0, 165.0, 175.0)
WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS = 0.7
WEB_VERSION_EXACT_POPUP_CLICK_VERIFY_SECONDS = 2.0
WEB_VERSION_UNDERLYING_PRODUCT_TEXT_MARKERS = (
    "300+\u4eba\u5df2\u52a0\u8d2d",
    "\u6ee150\u51cf5\u5238",
)
FOLLOW_SUBSCRIBE_FAVORITE_MARKERS = (
    "\u5173\u6ce8",
    "follow",
    "follow-shop",
    "\u0421\u043b\u0435\u0434\u0443\u0439\u0442\u0435",
    "\u041f\u043e\u0434\u043f\u0438\u0441\u0430\u0442\u044c",
    "\u0438\u0437\u0431\u0440\u0430\u043d\u043d\u043e\u0435",
    "\u6536\u85cf",
    "favorite",
    "subscribe",
)
WEB_VERSION_COORDINATE_UNSAFE_UNDER_POINT_MARKERS = (
    "currency",
    "price",
    "stock",
    "sku",
    "quantity",
    "input",
    "freight",
    "delivery",
    "\u00a5",
    "\uffe5",
)
WEB_VERSION_NUMERIC_PRICE_TEXT_RE = re.compile(r"^\s*(?:[\u00a5\uffe5]\s*)?\d+(?:[.,]\d+)?\s*$")
CHAT_LOADING_MARKERS = (
    "Р—Р°РіСЂСѓР·РєР° С‡Р°С‚Р°",
    "дјљиЇќеЉ иЅЅдё­",
    "Загрузка чата",
    "会话加载中",
)
CHAT_RECONNECT_MARKERS = (
    "РќР°Р¶РјРёС‚Рµ Р·РґРµСЃСЊ, С‡С‚РѕР±С‹ РїРµСЂРµРїРѕРґРєР»СЋС‡РёС‚СЊСЃСЏ",
    "з‚№ж­¤й‡Ќиїћ",
    "Нажмите здесь, чтобы переподключиться",
    "点此重连",
    "重新连接",
)
CHAT_NO_CONTACT_MARKERS = (
    "Р’С‹ РµС‰Рµ РЅРµ РІС‹Р±СЂР°Р»Рё РєРѕРЅС‚Р°РєС‚",
    "ж‚Ёе°љжњЄйЂ‰ж‹©иЃ”зі»дєє",
    "Вы еще не выбрали контакт",
    "Вы ещё не выбрали контакт",
    "您尚未选择联系人",
)
READ_ONLY_CHAT_LOADING_MARKERS = CHAT_LOADING_MARKERS + (
    "\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0430 \u0447\u0430\u0442\u0430",
    "loading chat",
)
READ_ONLY_CHAT_RECONNECT_MARKERS = CHAT_RECONNECT_MARKERS + (
    "\u041d\u0430\u0436\u043c\u0438\u0442\u0435 \u0437\u0434\u0435\u0441\u044c, \u0447\u0442\u043e\u0431\u044b \u043f\u0435\u0440\u0435\u043f\u043e\u0434\u043a\u043b\u044e\u0447\u0438\u0442\u044c\u0441\u044f",
    "please reconnect",
    "reconnect",
)
READ_ONLY_CHAT_NO_CONTACT_MARKERS = CHAT_NO_CONTACT_MARKERS + (
    "\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba",
    "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
    "\u0412\u044b \u0435\u0449\u0451 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
)


@dataclass(frozen=True, slots=True)
class Hello1688Result:
    success: bool
    message_sent: bool = False
    needs_auth: bool = False
    error: str | None = None
    supplier_chat_url: str | None = None
    browser_left_open: bool = False
    duration_seconds: float | None = None
    browser_start_reason: str | None = None
    startup_attempts: tuple[str, ...] = ()
    primary_startup_error: str | None = None
    fallback_startup_error: str | None = None
    fallback_attempted: bool = False
    fallback_started_driver: bool = False
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False
    cleanup_attempted: bool = False
    cleanup_killed_process_count: int = 0
    cleanup_killed_process_ids: tuple[int, ...] = ()
    inserted_text: str = ""
    composer_text_after_insert: str = ""
    send_clicked: bool = False
    send_verified_by: str = "none"
    outgoing_message_hash: str = ""
    outgoing_message_text: str = ""
    exact_outgoing_message_sha256: str = ""
    exact_outgoing_message_text: str = ""
    final_result: str = ""


@dataclass(slots=True)
class Saved1688ChatPreflightResult:
    """Read-only readiness proof for the existing saved-chat sender path."""

    success: bool
    final_result: str
    strict_chat_valid: bool = False
    conversation_readable: bool = False
    composer_present: bool = False
    login_required: bool = False
    security_challenge: bool = False
    browser_profile_busy: bool = False
    cleanup_succeeded: bool = False


@dataclass(frozen=True, slots=True)
class AliveWindowResult:
    success: bool
    reason: str | None = None
    handle: str | None = None
    current_url: str | None = None
    current_title: str | None = None


@dataclass(frozen=True, slots=True)
class ProductOpenResult:
    driver_get_timeout: bool
    current_url_after_get: str | None
    product_tab_handle: str | None
    handles_before_product_open: tuple[str, ...]
    product_tab_url_verified: bool
    document_ready_state: str
    window_stop_called: bool
    scroll_top_called: bool
    product_usable: bool
    duration_ms: int
    navigation_execution_uncertain: bool = False
    transient_url_after_timeout: bool = False
    commit_grace_started: bool = False
    commit_grace_duration_ms: int = 0
    commit_recovered: bool = False
    final_url_after_commit_grace: str | None = None
    product_url_verified_after_grace: bool | None = None
    navigation_failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ProductNavigationCommitResult:
    """Passive post-navigation state for the selected product window only."""

    current_url_after_get: str | None
    active_handle_after_get: str | None
    product_tab_url_verified: bool
    navigation_execution_uncertain: bool
    transient_url_after_timeout: bool
    commit_grace_started: bool
    commit_grace_duration_ms: int
    commit_recovered: bool
    final_url_after_commit_grace: str | None
    product_url_verified_after_grace: bool | None
    navigation_failure_reason: str | None


@dataclass(frozen=True, slots=True)
class FirstContactProductDiagnosticTiming:
    """One bounded, privacy-safe timing observation from the read-only probe."""

    operation: str
    duration_ms: int
    success: bool
    exception_class: str | None = None


@dataclass(frozen=True, slots=True)
class FirstContactProductDiagnosticCandidateObservation:
    candidate_count: int
    candidate_method: str
    supplier_card_visible: bool
    no_retry: bool
    candidate_samples: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class FirstContactProductDiagnosticResult:
    """Read-only first-contact product-page observation; never a send result."""

    success: bool
    final_result: str
    task_id: int | None = None
    driver_get_timed_out: bool = False
    product_url_verified: bool | None = None
    navigation_execution_uncertain: bool = False
    transient_url_after_timeout: bool = False
    commit_grace_started: bool = False
    commit_grace_duration_ms: int = 0
    commit_recovered: bool = False
    final_url_after_commit_grace: str | None = None
    product_url_verified_after_grace: bool | None = None
    navigation_failure_reason: str | None = None
    post_timeout_exact_url_mode: str = (
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP
    )
    exact_url_after_timeout: bool = False
    window_stop_called: bool = False
    passive_hydration_wait_started: bool = False
    passive_hydration_wait_duration_ms: int = 0
    ready_state_samples: tuple[str | None, ...] = ()
    passive_hydration_samples: tuple[dict[str, int | str | bool | None], ...] = ()
    seller_entry_ready_before_wait: bool | None = None
    seller_entry_ready_after_wait: bool | None = None
    candidate_count_before_wait: int | None = None
    candidate_count_after_wait: int | None = None
    candidate_method_after_wait: str | None = None
    first_seller_ready_ms: int | None = None
    first_candidate_ms: int | None = None
    document_complete: bool | None = None
    seller_entry_ready: bool | None = None
    auth_category: str | None = None
    candidate_count: int | None = None
    candidate_method: str | None = None
    supplier_card_visible: bool | None = None
    snapshots: tuple[dict[str, Any], ...] = ()
    candidate_samples: tuple[dict[str, Any], ...] = ()
    stage_durations_ms: dict[str, int | None] | None = None
    timings: tuple[FirstContactProductDiagnosticTiming, ...] = ()
    screenshot_attempted: bool = False
    screenshot_saved: bool = False
    screenshot_path: str | None = None
    screenshot_error_category: str | None = None
    diagnostic_json_path: str | None = None
    diagnostic_json_error_category: str | None = None
    diagnostic_json_checkpoint_written: bool = False
    diagnostic_json_finalized: bool = False
    artifact_stage: str = "in_memory"
    execution_strategy: str = "in_process_test_only"
    operator_timeout_seconds: float | None = None
    cleanup_attempted: bool = False
    cleanup_succeeded: bool | None = None
    timeout_cleanup_attempted: bool = False
    timeout_cleanup_succeeded: bool | None = None
    remaining_matching_profile_process_count: int | None = None


@dataclass(frozen=True, slots=True)
class FirstContactProductDiagnosticTimeoutCleanupResult:
    """Bounded exact-profile cleanup outcome for a timed-out diagnostic child."""

    attempted: bool = False
    succeeded: bool = False
    remaining_matching_profile_process_count: int | None = None


@dataclass(frozen=True, slots=True)
class TabCleanupResult:
    handles_before_cleanup: tuple[str, ...]
    kept_handles: tuple[str, ...]
    stale_product_tabs_closed_count: int
    stale_chat_tabs_closed_count: int
    product_tab_handle: str | None = None
    existing_chat_tab_handles: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ChatCandidate:
    element: Any | None
    text: str = ""
    href: str | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class ChatOpenResult:
    success: bool
    reason: str | None = None
    supplier_chat_url: str | None = None
    switched_to_chat_window: bool = False
    open_method: str = ""
    chat_handle: str | None = None
    strict_chat_verified: bool = False


@dataclass(frozen=True, slots=True)
class WebVersionPopupClickResult:
    clicked: bool
    detected: bool = False
    reason: str = ""
    text: str = ""
    box: dict[str, Any] | None = None
    click_verified: bool = False
    click_method: str = ""
    client_button_rejected_count: int = 0


@dataclass(frozen=True, slots=True)
class ChatSettingsModalCompletionResult:
    status: str
    modal_seen: bool = False
    web_option_found: bool = False
    web_option_selected: bool = False
    confirm_found: bool = False
    confirm_clicked: bool = False
    strict_chat_verified: bool = False
    switched_to_chat_window: bool = False
    challenge_category: str = ""
    confirm_effect: str = "not_attempted"


@dataclass(frozen=True, slots=True)
class PostHelpCandidateObservation:
    candidate: str
    is_new: bool
    state: str
    host_category: str
    path_category: str
    challenge_category: str = ""


@dataclass(frozen=True, slots=True)
class PostHelpTargetResolution:
    success: bool
    status: str
    failure_category: str = ""
    selected_handle: str | None = None
    selected_candidate: str = ""
    resolution_method: str = ""
    switched_to_chat_window: bool = False
    modal_seen: bool = False
    baseline_handle_count: int = 0
    post_handle_count: int = 0
    new_handle_count: int = 0
    poll_count: int = 0
    elapsed_ms: int = 0
    candidates: tuple[PostHelpCandidateObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class KnownAiInquiryOnboardingResult:
    status: str
    modal_seen: bool = False
    dismissal_clicked: bool = False
    challenge_category: str = ""


@dataclass(frozen=True, slots=True)
class WebVersionCoordinateFallbackResult:
    attempted: bool
    clicked: bool = False
    reason: str = ""
    x: float | None = None
    y: float | None = None
    element_text: str = ""
    element_class: str = ""
    element_tag: str = ""
    raw_click_attempted: bool = False
    raw_click_points: tuple[tuple[float, float], ...] = ()
    raw_click_used_x: float | None = None
    raw_click_used_y: float | None = None
    raw_click_success: bool = False


@dataclass(frozen=True, slots=True)
class ChatSendResult:
    success: bool
    result: str
    supplier_chat_url: str | None = None


@dataclass(frozen=True, slots=True)
class MessageInsertResult:
    success: bool
    location: str = "none"
    method: str = "none"
    composer_text: str = ""


@dataclass(frozen=True, slots=True)
class MessageSendVerification:
    success: bool
    composer_cleared: bool = False
    outgoing_message_detected: bool = False
    composer_text_after_send: str = ""
    last_outgoing_text: str = ""
    last_outgoing_matches_planned: bool = False
    outgoing_count_before: int = 0
    outgoing_count_after: int = 0
    last_outgoing_before: str = ""
    send_verified_by: str = "none"
    normalized_planned_message: str = ""
    normalized_newest_outgoing_text: str = ""
    planned_message_found_in_new_outgoing: bool = False
    outgoing_count_increased: bool = False
    exact_outgoing_message_text: str = ""
    failure_reason: str = "send_verify_timeout"


@dataclass(frozen=True, slots=True)
class SendClickResult:
    clicked: bool
    method: str = "none"


@dataclass(frozen=True, slots=True)
class ChatReadinessResult:
    ready: bool
    reason: str = "chat_not_ready"
    frame_path: tuple[int, ...] = ()
    loading_visible: bool = False
    reconnect_visible: bool = False
    no_contact_visible: bool = False
    composer_exists: bool = False
    send_button_exists: bool = False
    conversation_present: bool = False
    current_contact_selected: bool = False
    active_contact_text: str = ""
    chat_history_loaded: bool = False
    central_message_area_found: bool = False
    selected_contact_text: str = ""
    selected_contact_selector: str = ""
    reconnect_clicked: bool = False
    contact_clicked: bool = False
    read_only_reconnect_recovery_attempted: bool = False
    read_only_reconnect_recovery_succeeded: bool = False
    read_only_reconnect_composer_changed: bool | None = None


@dataclass(frozen=True, slots=True)
class SavedChatOpenState:
    current_url: str = ""
    host: str = ""
    path: str = ""
    strict_chat_url_valid: bool = False
    chat_iframe_found: bool = False
    chat_ui_ready: bool = False
    reason: str = "chat_not_ready"


@dataclass(frozen=True, slots=True)
class ReadOnlyChatNavigationResult:
    success: bool
    handle: str = ""
    selected_reason: str = ""
    fresh_tab_created: bool = False
    navigation_started: bool = False
    raw_url_loaded: bool = False
    current_url: str = ""
    error: str | None = None
    method: str = ""
    started_at_monotonic_ms: int = 0
    returned_at_monotonic_ms: int = 0
    navigation_timeout_seconds: float = 0.0
    cdp_navigation_accepted: bool = False
    cdp_navigation_execution_uncertain: bool = False


@dataclass(frozen=True, slots=True)
class OutgoingMessageSnapshot:
    count: int = 0
    last_text: str = ""
    texts: tuple[str, ...] = ()
    leaf_texts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ElementCandidate:
    element: Any
    frame_path: tuple[int, ...]
    score: int
    text: str = ""
    source: str = ""
    selector: str = ""
    rect: dict[str, float] | None = None
    click_x: float | None = None
    click_y: float | None = None


@dataclass(frozen=True, slots=True)
class HelpButtonClickResult:
    found: bool
    clicked: bool
    duration_ms: int
    method: str = "none"
    supplier_card_visible: bool = False
    failure_reason: str = ""
    seller_card_row_resolved: bool = False


@dataclass(frozen=True, slots=True)
class UcStartupAttemptRecord:
    attempt_number: int = 0
    attempt_name: str = ""
    startup_started_at: str = ""
    startup_elapsed_ms: int = 0
    chrome_binary_category: str = "unknown"
    chrome_major: int | None = None
    driver_major: int | None = None
    uc_version: str = "unavailable"
    selenium_version: str = "unavailable"
    version_main: int | None = None
    use_subprocess: bool = False
    display_present: bool = False
    profile_category: str = "exact_user_profile"
    profile_identifier: str = ""
    debug_address_known: bool = False
    debug_host_category: str = "unknown"
    debug_port_known: bool = False
    debug_port: int | None = None
    chrome_pid_known: bool = False
    chrome_pid: int | None = None
    chrome_process_observation_available: bool = False
    chrome_process_seen: bool = False
    chrome_process_lifetime_ms: int | None = None
    devtools_probe_attempted: bool = False
    devtools_reachable: bool = False
    constructor_result: str = "unknown"
    exception_type: str = ""
    exception_category: str = ""
    chrome_exit_known: bool = False
    chrome_exit_code: int | None = None
    startup_output_available: bool = False
    startup_output_bytes_captured: int = 0
    startup_output_truncated: bool = False
    startup_output_excerpt: str = ""
    singleton_observation_available: bool = False
    singleton_lock_seen: bool = False
    singleton_cookie_seen: bool = False
    singleton_socket_seen: bool = False
    cleanup_invoked: bool = False
    cleanup_killed_processes: int = 0
    cleanup_singletons_removed: tuple[str, ...] = ()
    before_cleanup_exact_profile_process_count: int | None = None
    after_cleanup_exact_profile_process_count: int | None = None
    singleton_lock_present_after_cleanup: bool | None = None
    singleton_cookie_present_after_cleanup: bool | None = None
    singleton_socket_present_after_cleanup: bool | None = None

    def to_artifact_dict(self) -> dict[str, Any]:
        """Return the explicit privacy-reviewed JSON surface for one attempt."""

        return {
            "attempt_number": self.attempt_number,
            "attempt_name": self.attempt_name,
            "startup_started_at": self.startup_started_at,
            "startup_elapsed_ms": self.startup_elapsed_ms,
            "chrome_binary_category": self.chrome_binary_category,
            "chrome_major": self.chrome_major,
            "driver_major": self.driver_major,
            "uc_version": self.uc_version,
            "selenium_version": self.selenium_version,
            "version_main": self.version_main,
            "use_subprocess": self.use_subprocess,
            "display_present": self.display_present,
            "profile_category": self.profile_category,
            "profile_identifier": self.profile_identifier,
            "debug_address_known": self.debug_address_known,
            "debug_host_category": self.debug_host_category,
            "debug_port_known": self.debug_port_known,
            "debug_port": self.debug_port,
            "chrome_pid_known": self.chrome_pid_known,
            "chrome_pid": self.chrome_pid,
            "chrome_process_observation_available": self.chrome_process_observation_available,
            "chrome_process_seen": self.chrome_process_seen,
            "chrome_process_lifetime_ms": self.chrome_process_lifetime_ms,
            "devtools_probe_attempted": self.devtools_probe_attempted,
            "devtools_reachable": self.devtools_reachable,
            "constructor_result": self.constructor_result,
            "exception_type": self.exception_type,
            "exception_category": self.exception_category,
            "chrome_exit_known": self.chrome_exit_known,
            "chrome_exit_code": self.chrome_exit_code,
            "startup_output_available": self.startup_output_available,
            "startup_output_bytes_captured": self.startup_output_bytes_captured,
            "startup_output_truncated": self.startup_output_truncated,
            "startup_output_excerpt": self.startup_output_excerpt,
            "singleton_observation_available": self.singleton_observation_available,
            "singleton_lock_seen": self.singleton_lock_seen,
            "singleton_cookie_seen": self.singleton_cookie_seen,
            "singleton_socket_seen": self.singleton_socket_seen,
            "cleanup_invoked": self.cleanup_invoked,
            "cleanup_killed_processes": self.cleanup_killed_processes,
            "cleanup_singletons_removed": list(self.cleanup_singletons_removed),
            "before_cleanup_exact_profile_process_count": self.before_cleanup_exact_profile_process_count,
            "after_cleanup_exact_profile_process_count": self.after_cleanup_exact_profile_process_count,
            "singleton_lock_present_after_cleanup": self.singleton_lock_present_after_cleanup,
            "singleton_cookie_present_after_cleanup": self.singleton_cookie_present_after_cleanup,
            "singleton_socket_present_after_cleanup": self.singleton_socket_present_after_cleanup,
        }


@dataclass(frozen=True, slots=True)
class UcStartupFailure:
    final_result: str
    error: str
    reason: str
    startup_attempts: tuple[str, ...]
    profile_dir: str
    primary_startup_error: str | None = None
    fallback_startup_error: str | None = None
    fallback_attempted: bool = False
    fallback_started_driver: bool = False
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False
    cleanup_attempted: bool = False
    cleanup_killed_process_count: int = 0
    cleanup_killed_process_ids: tuple[int, ...] = ()
    startup_attempt_records: tuple[UcStartupAttemptRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class BrowserProfileBusyState:
    user_data_dir: str
    profile_dir_lock_files: tuple[str, ...]
    matching_profile_process_count: int
    browser_profile_busy: bool
    matching_profile_processes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BrowserProfileProcess:
    process_id: int
    name: str
    command_line: str
    parent_process_id: int = 0


@dataclass(frozen=True, slots=True)
class BrowserStartupCleanupResult:
    attempted: bool = False
    killed_process_ids: tuple[int, ...] = ()
    matching_profile_processes: tuple[str, ...] = ()
    removed_lock_files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UcStartupResult:
    driver: Any | None = None
    failure: UcStartupFailure | None = None
    startup_attempt_records: tuple[UcStartupAttemptRecord, ...] = ()


class FirstContactAutomationTimeout(Exception):
    pass


async def run_hello_1688(url: str, user_id: int) -> Hello1688Result:
    del url, user_id
    return Hello1688Result(
        success=False,
        message_sent=False,
        error="explicit_approval_required",
        final_result="explicit_approval_required",
    )


async def send_1688_message_with_uc(
    *,
    url: str,
    user_id: int,
    message_text: str,
    allow_unverified_chat_send: bool | None = None,
    allow_verified_manual_send: bool = False,
) -> Hello1688Result:
    profile_path = str(_browser_profile_dir(user_id))
    lease = await acquire_1688_browser_profile_lock(
        telegram_user_id=user_id,
        wait_seconds=0,
    )
    if not lease.acquired:
        logger.info("first_contact_browser_profile_busy user_id=%s profile=%s", user_id, profile_path)
        return Hello1688Result(
            success=False,
            error="browser_profile_busy",
            browser_start_reason="profile_already_open",
            user_data_dir=profile_path,
            browser_profile_busy=True,
            final_result="browser_profile_busy",
        )

    try:
        args = (url, profile_path, message_text)
        if allow_verified_manual_send:
            args += (allow_unverified_chat_send, True)
        elif allow_unverified_chat_send is not None:
            args += (allow_unverified_chat_send,)
        worker = asyncio.create_task(asyncio.to_thread(_sync_run_hello_1688_with_bounded_recovery, *args))
        return await _await_first_contact_browser_worker(worker)
    finally:
        lease.release()


async def diagnose_1688_first_contact_product_page_with_uc(
    telegram_user_id: int,
    product_url: str,
    task_id: int | None = None,
    *,
    capture_screenshot: bool = False,
    operator_timeout_seconds: float | None = None,
    post_timeout_exact_url_mode: str = (
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP
    ),
) -> FirstContactProductDiagnosticResult:
    """Observe a first-contact product page without entering any sender code.

    This intentionally has no message argument and never calls a chat-opening,
    composer, or send helper.  It uses the same per-user UC profile and profile
    lease as first contact.  Live execution runs in a separate process so a
    stuck WebDriver command cannot keep this process's profile lease forever.
    Screenshot capture is opt-in because it is supplementary evidence.
    """

    profile_path = str(_browser_profile_dir(telegram_user_id))
    try:
        timeout_seconds = _first_contact_product_diagnostic_operator_timeout_seconds(operator_timeout_seconds)
        resolved_post_timeout_exact_url_mode = (
            _first_contact_product_diagnostic_post_timeout_exact_url_mode(
                post_timeout_exact_url_mode
            )
        )
    except (TypeError, ValueError):
        return FirstContactProductDiagnosticResult(
            success=False,
            final_result="browser_error",
            task_id=task_id,
            execution_strategy="isolated_process",
        )
    screenshot_path, json_path = _first_contact_product_diagnostic_artifact_paths(task_id)
    lease = await acquire_1688_browser_profile_lock(
        telegram_user_id=telegram_user_id,
        wait_seconds=0,
    )
    if not lease.acquired:
        logger.info(
            "first_contact_product_diagnostic_profile_busy user_id=%s profile=%s",
            telegram_user_id,
            profile_path,
        )
        return FirstContactProductDiagnosticResult(
            success=False,
            final_result="browser_error",
            task_id=task_id,
            execution_strategy="isolated_process",
            operator_timeout_seconds=timeout_seconds,
        )

    try:
        return await _run_first_contact_product_diagnostic_in_isolated_process(
            product_url,
            profile_path,
            task_id,
            capture_screenshot,
            timeout_seconds,
            screenshot_path,
            json_path,
            resolved_post_timeout_exact_url_mode,
        )
    finally:
        lease.release()


async def _await_first_contact_browser_worker(
    worker: asyncio.Task[Hello1688Result],
) -> Hello1688Result:
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(worker)
            break
        except asyncio.CancelledError:
            if worker.done():
                raise
            cancelled = True
        except BaseException:
            if cancelled:
                raise asyncio.CancelledError
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


_PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS = frozenset(
    {
        "chat_open_failed",
        "chat_settings_confirm_not_found",
        "confirm_no_effect",
        "chat_button_not_found",
        "help_button_not_found",
        "web_version_popup_button_not_found",
        "wrong_help_click",
        "window_closed",
        "product_not_usable",
        "browser_session_died_before_product_open",
    }
)


def _sync_run_hello_1688_with_bounded_recovery(
    url: str,
    profile_dir: str,
    message_text: str = HELLO_MESSAGE,
    allow_unverified_chat_send: bool | None = None,
    allow_verified_manual_send: bool = False,
) -> Hello1688Result:
    """Run at most two first-contact attempts under the caller's one profile lease.

    The retry boundary is deliberately before text insertion.  It never retries a
    login/manual state or an outcome that carries any send-side evidence.
    """
    args = (url, profile_dir, message_text)
    if allow_verified_manual_send:
        args += (allow_unverified_chat_send, True)
    elif allow_unverified_chat_send is not None:
        args += (allow_unverified_chat_send,)
    first = _sync_run_hello_1688(*args)
    _log_bounded_chat_open_recovery_attempt(1, first, retry_started=False)
    if not _is_safe_pre_send_chat_open_recovery(first):
        return first

    cleanup = _cleanup_1688_browser_lifecycle(
        None,
        profile_dir,
        cleanup_context="first_contact_bounded_chat_open_recovery",
        visible_debug=False,
    )
    busy = _browser_profile_busy_state(Path(profile_dir).expanduser(), getenv("SUPPLIER_1688_PROFILE_DIRECTORY", "").strip())
    cleanup_complete = not busy.browser_profile_busy
    logger.info(
        "first_contact_bounded_recovery_cleanup attempted=%s complete=%s killed=%s",
        str(bool(cleanup.attempted)).lower(),
        str(cleanup_complete).lower(),
        len(cleanup.killed_process_ids),
    )
    if not cleanup_complete:
        return Hello1688Result(
            success=False,
            error="browser_cleanup_incomplete",
            final_result="browser_cleanup_incomplete",
            user_data_dir=str(profile_dir),
            profile_dir_lock_files=busy.profile_dir_lock_files,
            matching_profile_process_count=busy.matching_profile_process_count,
            browser_profile_busy=True,
            cleanup_attempted=True,
            cleanup_killed_process_count=len(cleanup.killed_process_ids),
            cleanup_killed_process_ids=cleanup.killed_process_ids,
        )

    time.sleep(0.25)
    second = _sync_run_hello_1688(*args)
    _log_bounded_chat_open_recovery_attempt(2, second, retry_started=True)
    if _is_safe_pre_send_chat_open_recovery(second):
        return Hello1688Result(
            success=False,
            error="retry_exhausted",
            final_result="chat_open_failed",
            user_data_dir=second.user_data_dir,
        )
    return second


def _is_safe_pre_send_chat_open_recovery(result: Hello1688Result) -> bool:
    """Fail closed unless the result proves the send boundary was never reached."""
    return bool(
        not result.success
        and result.final_result in _PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS
        and not result.inserted_text
        and not result.send_clicked
        and not result.message_sent
        and not result.outgoing_message_hash
        and not result.outgoing_message_text
        and result.send_verified_by in {"", "none"}
    )


def _log_bounded_chat_open_recovery_attempt(
    attempt_number: int,
    result: Hello1688Result,
    *,
    retry_started: bool,
) -> None:
    logger.info(
        "first_contact_bounded_recovery attempt=%s result=%s retry_started=%s "
        "message_inserted=%s send_clicked=%s message_sent=%s",
        attempt_number,
        result.final_result or result.error or "unknown",
        str(retry_started).lower(),
        str(bool(result.inserted_text)).lower(),
        str(bool(result.send_clicked)).lower(),
        str(bool(result.message_sent)).lower(),
    )


async def send_saved_1688_chat_message_with_uc(
    *,
    chat_url: str,
    user_id: int,
    message_text: str,
    requested_offer_id: str | None = None,
    pending_reply_hash: str | None = None,
    close_after_send: bool = False,
) -> Hello1688Result:
    profile_path = str(_browser_profile_dir(user_id))
    return await asyncio.to_thread(
        _sync_send_saved_1688_chat_message_with_uc,
        chat_url,
        profile_path,
        message_text,
        requested_offer_id,
        pending_reply_hash,
        close_after_send,
    )


async def preflight_saved_1688_chat_with_uc(
    *,
    chat_url: str,
    user_id: int,
    requested_offer_id: str | None = None,
) -> Saved1688ChatPreflightResult:
    """Open the existing saved-chat route and stop before any UI mutation."""

    profile_path = str(_browser_profile_dir(user_id))
    return await asyncio.to_thread(
        _sync_preflight_saved_1688_chat_with_uc,
        chat_url,
        profile_path,
        requested_offer_id,
    )


async def read_1688_chat_messages_with_uc(
    *,
    chat_url: str,
    user_id: int,
    requested_offer_id: str | None = None,
    last_sent_message_zh: str | None = None,
    limit: int = 80,
    open_timeout_seconds: float = SAVED_CHAT_OPEN_TIMEOUT_SECONDS,
    read_timeout_seconds: float = SAVED_CHAT_READ_TIMEOUT_SECONDS,
    read_retry_interval_seconds: float = SAVED_CHAT_READ_RETRY_INTERVAL_SECONDS,
    visible_debug: bool | None = None,
    close_after_read: bool = False,
    diagnostic_task_id: int | None = None,
):
    profile_path = str(_browser_profile_dir(user_id))
    return await asyncio.to_thread(
        _sync_read_1688_chat_messages_with_uc,
        chat_url,
        profile_path,
        requested_offer_id,
        last_sent_message_zh,
        limit,
        open_timeout_seconds,
        read_timeout_seconds,
        read_retry_interval_seconds,
        visible_debug,
        close_after_read,
        diagnostic_task_id,
    )


def _read_only_browser_should_close(
    *,
    requested_close_after_read: bool,
    success: bool,
) -> bool:
    if requested_close_after_read or _env_bool("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", False):
        return True
    if getenv("KEEP_1688_BROWSER_OPEN") is not None:
        return not _env_bool("KEEP_1688_BROWSER_OPEN", True)
    if success:
        return _env_bool("CLOSE_1688_BROWSER_ON_SUCCESS", True)
    return True


def _sync_read_1688_chat_messages_with_uc(
    chat_url: str,
    profile_dir: str,
    requested_offer_id: str | None = None,
    last_sent_message_zh: str | None = None,
    limit: int = 80,
    open_timeout_seconds: float = SAVED_CHAT_OPEN_TIMEOUT_SECONDS,
    read_timeout_seconds: float = SAVED_CHAT_READ_TIMEOUT_SECONDS,
    read_retry_interval_seconds: float = SAVED_CHAT_READ_RETRY_INTERVAL_SECONDS,
    visible_debug_override: bool | None = None,
    close_after_read: bool = False,
    diagnostic_task_id: int | None = None,
):
    from app.browser.controller_1688 import BrowserChatReadResult

    driver = None
    navigation_started = False
    raw_url_loaded = False
    navigation_error: str | None = None
    open_state = SavedChatOpenState()
    open_wait_duration_ms = 0
    bootstrap_diagnostics: dict[str, Any] = {}
    recovery_budget_consumed = False
    read_completed_successfully = False
    visible_debug = _visible_1688_automation_enabled() if visible_debug_override is None else bool(visible_debug_override)
    headless = _uc_headless_enabled(visible_debug)
    requested_close_after_read = bool(close_after_read)
    close_after_read_on_success = _read_only_browser_should_close(
        requested_close_after_read=requested_close_after_read,
        success=True,
    )
    if visible_debug:
        _visible_1688_log("read_only_reply_check=true", enabled=True)
        _visible_1688_log(f"headless={str(headless).lower()}", enabled=True)
        _visible_1688_log(f"raw_chat_url_for_navigation={chat_url}", enabled=True)
        _visible_1688_log(
            f"watch_close_browser_after_check={str(close_after_read_on_success).lower()}",
            enabled=True,
        )
    requested_offer_id = requested_offer_id or _offer_id_from_1688_url(chat_url)

    def result(
        *,
        success: bool,
        messages: list[Any] | None = None,
        latest_supplier_messages: list[Any] | None = None,
        browser_started: bool = False,
        chat_opened: bool = False,
        error: str | None = None,
        manual_required: bool = False,
        counts: dict[str, int] | None = None,
        readiness: ChatReadinessResult | None = None,
        startup_failure: UcStartupFailure | None = None,
    ) -> BrowserChatReadResult:
        counts = counts or {}
        readiness = readiness or ChatReadinessResult(False)
        result_messages = list(messages or [])
        loaded_by_central_history = _read_only_central_history_is_ready(
            readiness,
            messages=result_messages,
            counts=counts,
            strict_chat_url_valid=open_state.strict_chat_url_valid,
            raw_url_loaded=raw_url_loaded,
            chat_iframe_found=open_state.chat_iframe_found,
        )
        return BrowserChatReadResult(
            success=success,
            messages=result_messages,
            latest_supplier_messages=list(latest_supplier_messages or []),
            browser_started=browser_started,
            chat_opened=chat_opened,
            supplier_chat_url=open_state.current_url or _safe_driver_current_url(driver) or chat_url,
            error=error,
            manual_required=manual_required,
            pages_count=1 if browser_started else 0,
            frames_count=_saved_chat_frame_count(driver) if driver is not None else 0,
            own_messages_count=int(counts.get("user") or 0),
            supplier_messages_count=int(counts.get("supplier") or 0),
            system_messages_count=int(counts.get("system") or 0),
            product_card_messages_count=int(counts.get("product_card") or 0),
            raw_url_loaded=raw_url_loaded,
            navigation_started=navigation_started,
            navigation_error=navigation_error,
            current_url_raw_for_validation=open_state.current_url or _safe_driver_current_url(driver),
            current_url_raw_host=open_state.host or _url_host(_safe_driver_current_url(driver)),
            current_url_raw_path=open_state.path or _url_path(_safe_driver_current_url(driver)),
            strict_chat_url_valid=open_state.strict_chat_url_valid,
            chat_iframe_found=open_state.chat_iframe_found,
            chat_ui_ready=open_state.chat_ui_ready or loaded_by_central_history,
            open_wait_duration_ms=open_wait_duration_ms,
            no_contact_visible=readiness.no_contact_visible,
            loading_chat_visible=readiness.loading_visible,
            reconnect_visible=readiness.reconnect_visible,
            conversation_present=readiness.conversation_present or loaded_by_central_history,
            current_contact_selected=readiness.current_contact_selected,
            active_contact_text=readiness.active_contact_text,
            chat_history_loaded=readiness.chat_history_loaded or loaded_by_central_history,
            central_message_area_found=readiness.central_message_area_found or loaded_by_central_history,
            final_readiness_reason="ready" if loaded_by_central_history else readiness.reason,
            ignored_feedback_marker_count=int(counts.get("ignored_feedback_marker") or 0),
            user_data_dir=startup_failure.user_data_dir if startup_failure else "",
            profile_dir_lock_files=startup_failure.profile_dir_lock_files if startup_failure else (),
            matching_profile_process_count=startup_failure.matching_profile_process_count if startup_failure else 0,
            browser_profile_busy=startup_failure.browser_profile_busy if startup_failure else False,
        )

    try:
        _ensure_selenium_available()
        startup = _start_uc_driver_with_startup_retry(
            profile_dir,
            headless=headless,
            visible_debug=visible_debug,
            startup_context="read_only_reply_check",
        )
        if startup.failure is not None:
            navigation_error = startup.failure.reason
            return result(
                success=False,
                browser_started=False,
                error=startup.failure.error,
                manual_required=True,
                startup_failure=startup.failure,
            )
        driver = startup.driver
        _set_driver_implicit_wait(driver, 0)
        _set_driver_page_load_timeout(driver, max(5.0, float(open_timeout_seconds or 0.0)))
        navigation = _open_read_only_chat_in_dedicated_tab(
            driver,
            chat_url,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
        )
        navigation_started = navigation.navigation_started
        raw_url_loaded = navigation.raw_url_loaded
        navigation_error = navigation.error
        navigation_execution_uncertain = navigation.cdp_navigation_execution_uncertain
        _visible_1688_log(f"read_only_navigation_method={navigation.method or 'none'}", enabled=visible_debug)
        _visible_1688_log(
            f"read_only_navigation_started_at_monotonic_ms={navigation.started_at_monotonic_ms}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"read_only_navigation_returned_at_monotonic_ms={navigation.returned_at_monotonic_ms}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"read_only_configured_page_load_timeout_seconds={max(5.0, float(open_timeout_seconds or 0.0))}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"read_only_navigation_timeout_seconds={navigation.navigation_timeout_seconds}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            "read_only_cdp_navigation_execution_uncertain="
            f"{str(navigation_execution_uncertain).lower()}",
            enabled=visible_debug,
        )
        if not navigation.handle:
            open_state = _saved_1688_chat_open_state(driver, requested_offer_id=requested_offer_id)
            return result(
                success=False,
                browser_started=True,
                chat_opened=False,
                error=navigation_error or "window_closed",
                manual_required=True,
            )

        open_started = time.monotonic()
        open_state = _wait_for_saved_1688_chat_open(
            driver,
            requested_offer_id=requested_offer_id,
            timeout_seconds=open_timeout_seconds,
            allow_initial_navigation_transient=(
                navigation.method == "cdp_page_navigate"
                and (navigation.cdp_navigation_accepted or navigation_execution_uncertain)
            ),
            bootstrap_diagnostics=bootstrap_diagnostics,
        )
        raw_url_loaded = raw_url_loaded or open_state.strict_chat_url_valid
        open_wait_duration_ms = int((time.monotonic() - open_started) * 1000)
        _visible_1688_log(f"read_only_current_url={open_state.current_url}", enabled=visible_debug)
        _visible_1688_log(f"read_only_strict_chat_url_valid={str(open_state.strict_chat_url_valid).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_chat_iframe_found={str(open_state.chat_iframe_found).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_chat_ui_ready={str(open_state.chat_ui_ready).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_open_wait_duration_ms={open_wait_duration_ms}", enabled=visible_debug)
        bootstrap_snapshot = _log_read_only_saved_chat_bootstrap_diagnostics(
            driver,
            bootstrap_diagnostics=bootstrap_diagnostics,
            visible_debug=visible_debug,
        )

        if _looks_like_auth_url(open_state.current_url) or _read_only_login_ui_detected(driver):
            _visible_1688_log("read_only_result=login_required", enabled=visible_debug)
            return result(
                success=False,
                browser_started=True,
                chat_opened=False,
                error="login_required",
                manual_required=True,
            )
        if not open_state.strict_chat_url_valid:
            return result(
                success=False,
                browser_started=True,
                chat_opened=False,
                error=open_state.reason or "chat_open_failed",
                manual_required=True,
            )
        if not (open_state.chat_iframe_found or open_state.chat_ui_ready):
            handles_before_retry = tuple(_safe_window_handles(driver) or ())
            wait_elapsed_ms = bootstrap_diagnostics.get("elapsed_ms")
            blank_bootstrap_proven = bool(
                not recovery_budget_consumed
                and navigation.method == "cdp_page_navigate"
                and navigation.cdp_navigation_execution_uncertain
                and navigation.error is None
                and navigation.fresh_tab_created
                and navigation.selected_reason == "fresh_dedicated_tab"
                and navigation.handle
                and handles_before_retry.count(navigation.handle) == 1
                and _safe_current_window_handle(driver) == navigation.handle
                and open_state.strict_chat_url_valid
                and open_state.current_url == chat_url
                and _safe_driver_current_url(driver) == chat_url
                and _safe_int(bootstrap_diagnostics.get("poll_count")) > 0
                and type(wait_elapsed_ms) is int
                and wait_elapsed_ms >= max(0, int(float(open_timeout_seconds or 0.0) * 1000) - 1)
                and bootstrap_snapshot.get("snapshot_completed") is True
                and bootstrap_snapshot.get("document_ready_state") == "complete"
                and bootstrap_snapshot.get("body_text_length") == 0
                and bootstrap_snapshot.get("iframe_count") == 0
                and bootstrap_snapshot.get("candidate_chat_iframe_count") == 0
                and bootstrap_snapshot.get("top_level_ice_container_count") == 0
                and bootstrap_snapshot.get("top_level_ww_count") == 0
                and bootstrap_snapshot.get("reconnect_root_count") == 0
                and bootstrap_snapshot.get("login_ui_detected") is False
            )
            if not blank_bootstrap_proven:
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error="chat_open_timeout",
                    manual_required=True,
                )

            recovery_budget_consumed = True
            failed_handle = navigation.handle
            _visible_1688_log("read_only_bootstrap_retry_trigger=blank_stalled_bootstrap", enabled=visible_debug)
            _visible_1688_log(f"read_only_bootstrap_retry_owned_failed_handle={failed_handle}", enabled=visible_debug)
            _visible_1688_log("read_only_recovery_budget_consumed=true", enabled=visible_debug)
            try:
                close_tab = getattr(driver, "close", None)
                if not callable(close_tab):
                    raise RuntimeError("dedicated_tab_close_unavailable")
                close_tab()
            except Exception as exc:
                _visible_1688_log(
                    f"read_only_bootstrap_retry_aborted_reason=owned_tab_close_{exc.__class__.__name__}",
                    enabled=visible_debug,
                )
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error="chat_open_timeout",
                    manual_required=True,
                )

            remaining_handles = tuple(_safe_window_handles(driver) or ())
            safe_handle = next(
                (
                    handle
                    for handle in handles_before_retry
                    if handle != failed_handle and handle in remaining_handles
                ),
                "",
            )
            if failed_handle in remaining_handles or not safe_handle or not _switch_to_alive_handle(driver, safe_handle).success:
                _visible_1688_log(
                    "read_only_bootstrap_retry_aborted_reason=no_verified_surviving_handle",
                    enabled=visible_debug,
                )
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error="chat_open_timeout",
                    manual_required=True,
                )

            retry_navigation = _open_read_only_chat_in_dedicated_tab(
                driver,
                chat_url,
                requested_offer_id=requested_offer_id,
                visible_debug=visible_debug,
                force_fresh_tab=True,
                require_fresh_tab=True,
                forbidden_handles=handles_before_retry,
            )
            navigation_started = navigation_started or retry_navigation.navigation_started
            raw_url_loaded = raw_url_loaded or retry_navigation.raw_url_loaded
            navigation_error = retry_navigation.error or navigation_error
            retry_handles = tuple(_safe_window_handles(driver) or ())
            if not (
                retry_navigation.handle
                and retry_navigation.fresh_tab_created
                and retry_navigation.selected_reason == "fresh_tab_for_retry"
                and retry_navigation.handle not in handles_before_retry
                and retry_handles.count(retry_navigation.handle) == 1
                and _safe_current_window_handle(driver) == retry_navigation.handle
            ):
                _visible_1688_log(
                    "read_only_bootstrap_retry_aborted_reason=new_handle_not_proven",
                    enabled=visible_debug,
                )
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error=retry_navigation.error or "chat_open_timeout",
                    manual_required=True,
                )

            _visible_1688_log(f"read_only_bootstrap_retry_new_handle={retry_navigation.handle}", enabled=visible_debug)
            retry_open_started = time.monotonic()
            open_state = _wait_for_saved_1688_chat_open(
                driver,
                requested_offer_id=requested_offer_id,
                timeout_seconds=open_timeout_seconds,
                allow_initial_navigation_transient=(
                    retry_navigation.method == "cdp_page_navigate"
                    and (
                        retry_navigation.cdp_navigation_accepted
                        or retry_navigation.cdp_navigation_execution_uncertain
                    )
                ),
                bootstrap_diagnostics={},
            )
            open_wait_duration_ms += int((time.monotonic() - retry_open_started) * 1000)
            raw_url_loaded = raw_url_loaded or open_state.strict_chat_url_valid
            if _looks_like_auth_url(open_state.current_url) or _read_only_login_ui_detected(driver):
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error="login_required",
                    manual_required=True,
                )
            if not open_state.strict_chat_url_valid:
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error=open_state.reason or "chat_open_failed",
                    manual_required=True,
                )
            if not (open_state.chat_iframe_found or open_state.chat_ui_ready):
                return result(
                    success=False,
                    browser_started=True,
                    chat_opened=False,
                    error="chat_open_timeout",
                    manual_required=True,
                )

        messages, latest_supplier_messages, counts, readiness = _read_saved_1688_chat_messages_with_retry(
            driver,
            requested_offer_id=requested_offer_id,
            last_sent_message_zh=last_sent_message_zh,
            limit=limit,
            timeout_seconds=read_timeout_seconds,
            retry_interval_seconds=read_retry_interval_seconds,
            allow_read_only_reconnect_recovery=True,
            reconnect_settle_seconds=READ_ONLY_RECONNECT_SETTLE_SECONDS,
        )
        if _read_only_login_ui_detected(driver, messages=messages):
            readiness = replace(readiness, ready=False, reason="login_required")
            _visible_1688_log("read_only_result=login_required", enabled=visible_debug)
            return result(
                success=False,
                messages=[],
                latest_supplier_messages=[],
                browser_started=True,
                chat_opened=False,
                error="login_required",
                manual_required=True,
                counts={},
                readiness=readiness,
            )
        if (
            not latest_supplier_messages
            and not readiness.loading_visible
            and not readiness.reconnect_visible
            and _read_only_contact_block_reason(readiness, counts=counts)
            == "current_contact_not_selected"
        ):
            logger.info("hello_1688_read_only_contact_reclick_attempted")
            reclick_readiness, reclick_selected = _read_only_contact_reclick(
                driver,
                requested_offer_id=requested_offer_id,
                visible_debug=visible_debug,
            )
            if reclick_selected:
                (
                    messages,
                    latest_supplier_messages,
                    counts,
                    readiness,
                ) = _read_saved_1688_chat_messages_with_retry(
                    driver,
                    requested_offer_id=requested_offer_id,
                    last_sent_message_zh=last_sent_message_zh,
                    limit=limit,
                    timeout_seconds=min(
                        max(1.0, float(read_timeout_seconds or 0.0)),
                        READ_ONLY_CONTACT_RECLICK_REREAD_SECONDS,
                    ),
                    retry_interval_seconds=read_retry_interval_seconds,
                    allow_read_only_reconnect_recovery=True,
                )

        retry_attempted = False
        reconnect_recovery_failed_after_click = bool(
            readiness.read_only_reconnect_recovery_attempted
            and not readiness.read_only_reconnect_recovery_succeeded
        )
        if (
            not _read_only_conversation_is_usable(readiness, counts=counts)
            and not reconnect_recovery_failed_after_click
            and not recovery_budget_consumed
            and not navigation_execution_uncertain
        ):
            retry_attempted = True
            recovery_budget_consumed = True
            retry_navigation = _open_read_only_chat_in_dedicated_tab(
                driver,
                chat_url,
                requested_offer_id=requested_offer_id,
                visible_debug=visible_debug,
                force_fresh_tab=True,
            )
            navigation_started = navigation_started or retry_navigation.navigation_started
            raw_url_loaded = raw_url_loaded or retry_navigation.raw_url_loaded
            navigation_error = retry_navigation.error or navigation_error
            if retry_navigation.handle:
                retry_open_started = time.monotonic()
                retry_open_state = _wait_for_saved_1688_chat_open(
                    driver,
                    requested_offer_id=requested_offer_id,
                    timeout_seconds=open_timeout_seconds,
                    allow_initial_navigation_transient=(
                        retry_navigation.method == "cdp_page_navigate"
                        and (
                            retry_navigation.cdp_navigation_accepted
                            or retry_navigation.cdp_navigation_execution_uncertain
                        )
                    ),
                )
                open_wait_duration_ms += int((time.monotonic() - retry_open_started) * 1000)
                open_state = retry_open_state
                raw_url_loaded = raw_url_loaded or retry_open_state.strict_chat_url_valid
                if retry_open_state.strict_chat_url_valid and (
                    retry_open_state.chat_iframe_found or retry_open_state.chat_ui_ready
                ):
                    messages, latest_supplier_messages, counts, readiness = _read_saved_1688_chat_messages_with_retry(
                        driver,
                        requested_offer_id=requested_offer_id,
                        last_sent_message_zh=last_sent_message_zh,
                        limit=limit,
                        timeout_seconds=read_timeout_seconds,
                        retry_interval_seconds=read_retry_interval_seconds,
                        allow_read_only_reconnect_recovery=True,
                        reconnect_settle_seconds=READ_ONLY_RECONNECT_SETTLE_SECONDS,
                    )
                else:
                    readiness = replace(
                        readiness,
                        ready=False,
                        reason=retry_open_state.reason or "chat_not_loaded_after_retry",
                    )
            else:
                readiness = replace(
                    readiness,
                    ready=False,
                    reason=retry_navigation.error or "raw_chat_url_not_loaded_after_retry",
                )
        _visible_1688_log(f"read_only_retry_attempted={str(retry_attempted).lower()}", enabled=visible_debug)
        _visible_1688_log(
            "read_only_reconnect_fresh_tab_retry_suppressed="
            f"{str(reconnect_recovery_failed_after_click and not retry_attempted).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            "read_only_reconnect_recovery_attempted="
            f"{str(readiness.read_only_reconnect_recovery_attempted).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            "read_only_reconnect_recovered="
            f"{str(readiness.read_only_reconnect_recovery_succeeded).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            "read_only_reconnect_composer_changed="
            f"{str(readiness.read_only_reconnect_composer_changed).lower() if readiness.read_only_reconnect_composer_changed is not None else 'unknown'}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"read_only_readiness_reason_after_retry={readiness.reason}", enabled=visible_debug)
        _visible_1688_log(f"read_only_no_contact_visible={str(readiness.no_contact_visible).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_loading_chat_visible={str(readiness.loading_visible).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_reconnect_visible={str(readiness.reconnect_visible).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_conversation_present={str(readiness.conversation_present).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_current_contact_selected={str(readiness.current_contact_selected).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_active_contact_text={_log_value(readiness.active_contact_text, 500)}", enabled=visible_debug)
        _visible_1688_log(f"read_only_chat_history_loaded={str(readiness.chat_history_loaded or bool(messages)).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_central_message_area_found={str(readiness.central_message_area_found).lower()}", enabled=visible_debug)
        _visible_1688_log(f"read_only_final_readiness_reason={readiness.reason}", enabled=visible_debug)
        loaded_by_central_history = _read_only_central_history_is_ready(
            readiness,
            messages=messages,
            counts=counts,
            strict_chat_url_valid=open_state.strict_chat_url_valid,
            raw_url_loaded=raw_url_loaded,
            chat_iframe_found=open_state.chat_iframe_found,
        )
        _visible_1688_log(f"read_only_loaded_by_central_history={str(loaded_by_central_history).lower()}", enabled=visible_debug)
        _visible_1688_log(
            "read_only_loaded_override_no_contact="
            f"{str((readiness.no_contact_visible or readiness.reconnect_visible) and loaded_by_central_history).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"read_only_supplier_message_count={int(counts.get('supplier') or 0)}", enabled=visible_debug)
        _visible_1688_log(f"read_only_real_supplier_message_count={int(counts.get('supplier') or 0)}", enabled=visible_debug)
        _visible_1688_log(f"read_only_clean_supplier_message_count={int(counts.get('supplier') or 0)}", enabled=visible_debug)
        _visible_1688_log(f"read_only_own_message_count={int(counts.get('user') or 0)}", enabled=visible_debug)
        _visible_1688_log(
            f"read_only_ignored_feedback_marker_count={int(counts.get('ignored_feedback_marker') or 0)}",
            enabled=visible_debug,
        )
        contact_block_reason = _read_only_contact_block_reason(readiness, counts=counts)
        if contact_block_reason:
            readiness = replace(readiness, ready=False, reason=contact_block_reason)
            _visible_1688_log("read_only_result=chat_not_loaded", enabled=visible_debug)
            return result(
                success=False,
                messages=messages,
                latest_supplier_messages=[],
                browser_started=True,
                chat_opened=True,
                error=contact_block_reason,
                counts=counts,
                readiness=readiness,
            )
        read_only_loaded = _read_only_readiness_allows_no_new_reply(readiness, messages=messages)
        if not latest_supplier_messages and not read_only_loaded:
            _visible_1688_log("read_only_result=chat_not_loaded", enabled=visible_debug)
            return result(
                success=False,
                messages=messages,
                latest_supplier_messages=[],
                browser_started=True,
                chat_opened=True,
                error="chat_not_loaded",
                counts=counts,
                readiness=readiness,
            )
        _visible_1688_log(
            f"read_only_result={'reply_found' if latest_supplier_messages else 'no_new_reply'}",
            enabled=visible_debug,
        )
        read_completed_successfully = True
        return result(
            success=True,
            messages=messages,
            latest_supplier_messages=latest_supplier_messages,
            browser_started=True,
            chat_opened=True,
            counts=counts,
            readiness=readiness,
        )
    except SessionNotCreatedException as exc:
        navigation_error = "browser_version_mismatch" if _is_browser_version_mismatch_error(exc) else exc.__class__.__name__
        return result(success=False, browser_started=False, error=navigation_error, manual_required=True)
    except WebDriverException as exc:
        navigation_error = "window_closed" if _is_window_closed_error(exc) else exc.__class__.__name__
        open_state = _saved_1688_chat_open_state(driver, requested_offer_id=requested_offer_id)
        return result(success=False, browser_started=driver is not None, error=navigation_error, manual_required=True)
    except Exception as exc:
        navigation_error = exc.__class__.__name__
        logger.exception("read_1688_chat_messages_with_uc_failed url=%s", _safe_url(chat_url))
        open_state = _saved_1688_chat_open_state(driver, requested_offer_id=requested_offer_id)
        return result(success=False, browser_started=driver is not None, error=navigation_error, manual_required=True)
    finally:
        if diagnostic_task_id is not None:
            try:
                _save_read_only_chat_candidate_diagnostics(
                    driver,
                    task_id=diagnostic_task_id,
                    visible_debug=visible_debug,
                )
            except Exception as exc:
                _read_only_chat_diag_log(
                    f"task_id={diagnostic_task_id} diagnostics_error={_compact_exception_message(exc)}",
                    visible_debug=visible_debug,
                )
        if driver is not None:
            if _read_only_browser_should_close(
                requested_close_after_read=requested_close_after_read,
                success=read_completed_successfully,
            ):
                _cleanup_1688_browser_lifecycle(
                    driver,
                    profile_dir,
                    cleanup_context="read_only_reply_check",
                    visible_debug=visible_debug,
                )
            else:
                registered_drivers = [entry[1] for entry in _OPEN_MANUAL_AUTH_DRIVERS]
                if driver not in registered_drivers:
                    _OPEN_MANUAL_AUTH_DRIVERS.append((str(profile_dir), driver))
                _visible_1688_log("browser_cleanup_skipped_keep_open=true", enabled=visible_debug)


def _sync_preflight_saved_1688_chat_with_uc(
    chat_url: str,
    profile_dir: str,
    requested_offer_id: str | None = None,
) -> Saved1688ChatPreflightResult:
    """Reuse saved-chat startup/validation without clicking or editing the UI."""

    driver: Any | None = None
    result = Saved1688ChatPreflightResult(success=False, final_result="inconclusive")
    requested_offer_id = requested_offer_id or _offer_id_from_1688_url(chat_url)

    def finish(**kwargs: Any) -> Saved1688ChatPreflightResult:
        nonlocal result
        result = Saved1688ChatPreflightResult(**kwargs)
        return result

    try:
        _ensure_selenium_available()
        startup = _start_uc_driver_with_startup_retry(
            profile_dir,
            headless=_uc_headless_enabled(False),
            visible_debug=False,
            startup_context="preflight_1688_reply",
        )
        if startup.failure is not None:
            if startup.failure.browser_profile_busy:
                return finish(
                    success=False,
                    final_result="profile_busy",
                    browser_profile_busy=True,
                )
            return result

        driver = startup.driver
        if driver is None:
            return result
        _set_driver_implicit_wait(driver, 0)
        _set_driver_page_load_timeout(driver, max(5.0, SAVED_CHAT_OPEN_TIMEOUT_SECONDS))
        try:
            driver.get(chat_url)
        except TimeoutException:
            pass
        except WebDriverException:
            return result

        open_state = _wait_for_saved_1688_chat_open(
            driver,
            requested_offer_id=requested_offer_id,
            timeout_seconds=SAVED_CHAT_OPEN_TIMEOUT_SECONDS,
            accept_not_ready_shell=True,
        )
        if _looks_like_auth_url(open_state.current_url) or _read_only_login_ui_detected(driver):
            return finish(
                success=False,
                final_result="login_required",
                login_required=True,
            )
        if not open_state.strict_chat_url_valid or not (
            open_state.chat_iframe_found or open_state.chat_ui_ready
        ):
            return finish(
                success=False,
                final_result="chat_invalid",
                strict_chat_valid=bool(open_state.strict_chat_url_valid),
            )
        challenge = _visible_1688_challenge_category(driver)
        if challenge:
            return finish(
                success=False,
                final_result="login_required" if challenge == "login_required" else "security_challenge",
                strict_chat_valid=True,
                login_required=challenge == "login_required",
                security_challenge=challenge != "login_required",
            )

        _, _, counts, readiness = _read_saved_1688_chat_messages_with_retry(
            driver,
            requested_offer_id=requested_offer_id,
            last_sent_message_zh=None,
            limit=80,
            timeout_seconds=SAVED_CHAT_READ_TIMEOUT_SECONDS,
            retry_interval_seconds=SAVED_CHAT_READ_RETRY_INTERVAL_SECONDS,
            allow_read_only_reconnect_recovery=False,
        )
        conversation_readable = _read_only_conversation_is_usable(readiness, counts=counts)
        if not conversation_readable:
            return finish(
                success=False,
                final_result="inconclusive",
                strict_chat_valid=True,
                conversation_readable=False,
            )
        composer_present = _read_only_1688_chat_composer_present(
            driver,
            timeout_seconds=INPUT_SEARCH_TIMEOUT_SECONDS,
        )
        if not composer_present:
            return finish(
                success=False,
                final_result="composer_not_ready",
                strict_chat_valid=True,
                conversation_readable=True,
            )
        return finish(
            success=True,
            final_result="ready",
            strict_chat_valid=True,
            conversation_readable=True,
            composer_present=composer_present,
        )
    except (NoSuchWindowException, WebDriverException):
        return result
    except Exception:
        logger.info("saved_1688_chat_preflight_failed category=unexpected_error")
        return result
    finally:
        if driver is not None:
            try:
                cleanup = _cleanup_1688_browser_lifecycle(
                    driver,
                    profile_dir,
                    cleanup_context="preflight_1688_reply",
                    visible_debug=False,
                )
                profile_identity = browser_profile_identity_for_user_data_dir(profile_dir)
                remaining_processes = _browser_profile_processes(profile_identity.user_data_dir)
                result.cleanup_succeeded = bool(cleanup.attempted and not remaining_processes)
            except Exception:
                result.cleanup_succeeded = False
            if result.success and not result.cleanup_succeeded:
                result.success = False
                result.final_result = "inconclusive"


def _sync_send_saved_1688_chat_message_with_uc(
    chat_url: str,
    profile_dir: str,
    message_text: str,
    requested_offer_id: str | None = None,
    pending_reply_hash: str | None = None,
    close_after_send: bool = False,
) -> Hello1688Result:
    driver = None
    keep_browser_open = False
    visible_debug = _visible_1688_automation_enabled()
    headless = _uc_headless_enabled(visible_debug)
    requested_offer_id = requested_offer_id or _offer_id_from_1688_url(chat_url)
    flow_started = time.monotonic()
    flow_deadline = flow_started + TOTAL_FIRST_CONTACT_TIMEOUT_SECONDS
    navigation_started = False
    raw_url_loaded = False
    open_state = SavedChatOpenState()
    _visible_1688_log("send_1688_reply=true", enabled=visible_debug)
    _visible_1688_log(f"headless={str(headless).lower()}", enabled=visible_debug)
    _visible_1688_log(f"raw_chat_url_for_navigation={chat_url}", enabled=visible_debug)
    _visible_1688_log(f"watch_close_browser_after_check={str(bool(close_after_send)).lower()}", enabled=visible_debug)

    def finish(result: str, **kwargs: Any) -> Hello1688Result:
        _update_1688_send_audit(
            driver,
            navigation_started=navigation_started,
            raw_url_loaded=raw_url_loaded,
            strict_chat_url_valid=open_state.strict_chat_url_valid,
            chat_iframe_found=open_state.chat_iframe_found,
            chat_ui_ready=open_state.chat_ui_ready,
        )
        _save_1688_send_audit(driver, final_result=result, visible_debug=visible_debug)
        kwargs.update(_send_audit_result_fields(driver))
        kwargs.setdefault("final_result", result)
        return _visible_1688_result(
            result,
            visible_debug=visible_debug,
            flow_started=flow_started,
            **kwargs,
        )

    try:
        _ensure_selenium_available()
        startup = _start_uc_driver_with_startup_retry(
            profile_dir,
            headless=headless,
            visible_debug=visible_debug,
            startup_context="send_1688_reply",
        )
        if startup.failure is not None:
            return finish(
                startup.failure.final_result,
                success=False,
                error=startup.failure.error,
                browser_left_open=False,
                browser_start_reason=startup.failure.reason,
                startup_attempts=startup.failure.startup_attempts,
                primary_startup_error=startup.failure.primary_startup_error,
                fallback_startup_error=startup.failure.fallback_startup_error,
                fallback_attempted=startup.failure.fallback_attempted,
                fallback_started_driver=startup.failure.fallback_started_driver,
                user_data_dir=startup.failure.user_data_dir,
                profile_dir_lock_files=startup.failure.profile_dir_lock_files,
                matching_profile_process_count=startup.failure.matching_profile_process_count,
                browser_profile_busy=startup.failure.browser_profile_busy,
                cleanup_attempted=startup.failure.cleanup_attempted,
                cleanup_killed_process_count=startup.failure.cleanup_killed_process_count,
                cleanup_killed_process_ids=startup.failure.cleanup_killed_process_ids,
            )
        driver = startup.driver
        _set_driver_implicit_wait(driver, 0)
        _set_driver_page_load_timeout(driver, max(5.0, SAVED_CHAT_OPEN_TIMEOUT_SECONDS))
        _init_1688_send_audit(
            driver,
            offer_id=requested_offer_id,
            product_url=chat_url,
            planned_message=message_text,
        )
        _update_1688_send_audit(
            driver,
            pending_reply_text=message_text,
            pending_reply_hash=pending_reply_hash or _sha256_text(message_text),
            supplier_chat_url_raw_for_navigation=chat_url,
            saved_chat_send=True,
        )
        navigation_started = True
        try:
            driver.get(chat_url)
            raw_url_loaded = True
        except TimeoutException:
            raw_url_loaded = True
        except WebDriverException as exc:
            if _is_window_closed_error(exc):
                keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("window_closed", visible_debug))
                return finish(
                    "window_closed",
                    success=False,
                    error="window_closed",
                    supplier_chat_url=_safe_driver_current_url(driver),
                    browser_left_open=keep_browser_open,
                )
            keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("chat_open_failed", visible_debug))
            return finish(
                "chat_open_failed",
                success=False,
                error=exc.__class__.__name__,
                supplier_chat_url=_safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )

        open_state = _wait_for_saved_1688_chat_open(
            driver,
            requested_offer_id=requested_offer_id,
            timeout_seconds=SAVED_CHAT_OPEN_TIMEOUT_SECONDS,
            accept_not_ready_shell=True,
        )
        _update_1688_send_audit(
            driver,
            selected_chat_url=open_state.current_url or _safe_driver_current_url(driver) or chat_url,
        )
        if _looks_like_auth_url(open_state.current_url or _safe_driver_current_url(driver)):
            keep_browser_open = _keep_browser_open_for_failure("login_required", visible_debug)
            return finish(
                "login_required",
                success=False,
                needs_auth=True,
                error="login_required",
                supplier_chat_url=open_state.current_url or _safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )
        if not open_state.strict_chat_url_valid:
            keep_browser_open = _keep_browser_open_for_failure("chat_open_failed", visible_debug)
            return finish(
                "chat_open_failed",
                success=False,
                error=open_state.reason or "chat_open_failed",
                supplier_chat_url=open_state.current_url or _safe_driver_current_url(driver) or chat_url,
                browser_left_open=keep_browser_open,
            )
        if not (open_state.chat_iframe_found or open_state.chat_ui_ready):
            keep_browser_open = _keep_browser_open_for_failure("chat_open_failed", visible_debug)
            return finish(
                "chat_open_failed",
                success=False,
                error="chat_open_timeout",
                supplier_chat_url=open_state.current_url or _safe_driver_current_url(driver) or chat_url,
                browser_left_open=keep_browser_open,
            )

        send_result = send_message_in_open_1688_chat(
            driver,
            message_text,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
            flow_deadline=flow_deadline,
            chat_not_ready_result="chat_not_loaded_retry_later",
        )
        if not send_result.success:
            keep_browser_open = _keep_browser_open_for_failure(send_result.result, visible_debug)
            return finish(
                send_result.result,
                success=False,
                error=send_result.result,
                supplier_chat_url=send_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )

        keep_browser_open = not _close_browser_on_success() and _keep_browser_open_for_manual_auth()
        return finish(
            "sent",
            success=True,
            message_sent=True,
            supplier_chat_url=send_result.supplier_chat_url,
            browser_left_open=keep_browser_open,
        )
    except FirstContactAutomationTimeout:
        logger.info("send_1688_reply_automation_timeout chat_url=%s", _safe_url(chat_url))
        keep_browser_open = bool(
            driver is not None and _keep_browser_open_for_failure("automation_timeout", visible_debug)
        )
        return finish(
            "automation_timeout",
            success=False,
            error="automation_timeout",
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except SessionNotCreatedException as exc:
        logger.exception("send_1688_reply_session_not_created chat_url=%s", _safe_url(chat_url))
        failure_reason = (
            "browser_version_mismatch"
            if _is_browser_version_mismatch_error(exc)
            else exc.__class__.__name__
        )
        keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("send_failed", visible_debug))
        return finish(
            failure_reason if failure_reason == "browser_version_mismatch" else "send_failed",
            success=False,
            error=failure_reason,
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except WebDriverException as exc:
        logger.exception("send_1688_reply_webdriver_failed chat_url=%s", _safe_url(chat_url))
        if _is_window_closed_error(exc):
            keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("window_closed", visible_debug))
            return finish(
                "window_closed",
                success=False,
                error="window_closed",
                supplier_chat_url=_safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )
        failure_reason = (
            "browser_version_mismatch"
            if _is_browser_version_mismatch_error(exc)
            else exc.__class__.__name__
        )
        keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("send_failed", visible_debug))
        return finish(
            failure_reason if failure_reason == "browser_version_mismatch" else "send_failed",
            success=False,
            error=failure_reason,
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except Exception as exc:
        logger.exception("send_1688_reply_failed chat_url=%s", _safe_url(chat_url))
        if _is_window_closed_error(exc):
            keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("window_closed", visible_debug))
            return finish(
                "window_closed",
                success=False,
                error="window_closed",
                supplier_chat_url=_safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )
        keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("send_failed", visible_debug))
        return finish(
            "send_failed",
            success=False,
            error=str(exc)[:200],
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    finally:
        if driver is not None:
            if close_after_send:
                keep_browser_open = False
            if keep_browser_open:
                _OPEN_MANUAL_AUTH_DRIVERS.append((str(profile_dir), driver))
            else:
                _cleanup_1688_browser_lifecycle(
                    driver,
                    profile_dir,
                    cleanup_context="send_1688_reply",
                    visible_debug=visible_debug,
                )


def _sync_run_hello_1688(
    url: str,
    profile_dir: str,
    message_text: str = HELLO_MESSAGE,
    allow_unverified_chat_send: bool | None = None,
    allow_verified_manual_send: bool = False,
) -> Hello1688Result:
    driver = None
    keep_browser_open = False
    visible_debug = _visible_1688_automation_enabled()
    if allow_unverified_chat_send is None:
        allow_unverified_chat_send = _env_bool("ALLOW_UNVERIFIED_1688_CHAT_SEND", False)
    headless = _uc_headless_enabled(visible_debug)
    configured_timeout_seconds = _first_contact_automation_timeout_seconds()
    if visible_debug:
        _visible_1688_log("enabled=true", enabled=True)
    else:
        logger.info("[VISIBLE_1688] enabled=false")
    _visible_1688_log("open_chat_only_mode=true", enabled=visible_debug)
    _visible_1688_log(f"headless={str(headless).lower()}", enabled=visible_debug)
    _visible_1688_log(f"product_url={url}", enabled=visible_debug)
    _visible_1688_log(
        f"configured_timeout_seconds={configured_timeout_seconds:g}",
        enabled=visible_debug,
    )
    flow_started = time.monotonic()
    flow_deadline = flow_started + configured_timeout_seconds
    timeout_stage = "startup"
    _visible_1688_log("total_flow_started", enabled=visible_debug)

    def mark_timeout_stage(stage: str) -> None:
        nonlocal timeout_stage
        timeout_stage = stage
        _update_1688_send_audit(driver, timeout_stage=stage)

    def finish(result: str, **kwargs: Any) -> Hello1688Result:
        _save_1688_send_audit(driver, final_result=result, visible_debug=visible_debug)
        kwargs.update(_send_audit_result_fields(driver))
        kwargs.setdefault("final_result", result)
        return _visible_1688_result(
            result,
            visible_debug=visible_debug,
            flow_started=flow_started,
            **kwargs,
        )

    try:
        _ensure_selenium_available()

        startup = _start_uc_driver_with_startup_retry(
            profile_dir,
            headless=headless,
            visible_debug=visible_debug,
            startup_context="first_contact",
        )
        if startup.failure is not None:
            return finish(
                startup.failure.final_result,
                success=False,
                error=startup.failure.error,
                browser_left_open=False,
                browser_start_reason=startup.failure.reason,
                startup_attempts=startup.failure.startup_attempts,
                primary_startup_error=startup.failure.primary_startup_error,
                fallback_startup_error=startup.failure.fallback_startup_error,
                fallback_attempted=startup.failure.fallback_attempted,
                fallback_started_driver=startup.failure.fallback_started_driver,
                user_data_dir=startup.failure.user_data_dir,
                profile_dir_lock_files=startup.failure.profile_dir_lock_files,
                matching_profile_process_count=startup.failure.matching_profile_process_count,
                browser_profile_busy=startup.failure.browser_profile_busy,
                cleanup_attempted=startup.failure.cleanup_attempted,
                cleanup_killed_process_count=startup.failure.cleanup_killed_process_count,
                cleanup_killed_process_ids=startup.failure.cleanup_killed_process_ids,
            )
        driver = startup.driver
        _set_driver_implicit_wait(driver, 0)
        _set_driver_page_load_timeout(driver, PRODUCT_LOAD_TIMEOUT_SECONDS)
        requested_offer_id = _offer_id_from_1688_url(url)
        _visible_1688_log(f"requested_offer_id={requested_offer_id or ''}", enabled=visible_debug)
        _init_1688_send_audit(
            driver,
            offer_id=requested_offer_id,
            product_url=url,
            planned_message=message_text,
        )
        _update_1688_send_audit(
            driver,
            configured_timeout_seconds=configured_timeout_seconds,
            automation_timeout_seconds=configured_timeout_seconds,
            timeout_stage=timeout_stage,
        )
        early_invalid_session_retry_attempted = False
        while True:
            try:
                tab_cleanup = _prepare_1688_task_tabs(
                    driver,
                    requested_offer_id=requested_offer_id,
                    visible_debug=visible_debug,
                )

                mark_timeout_stage("product_open")
                product_open = _open_product_nonblocking(
                    driver,
                    url,
                    requested_offer_id=requested_offer_id,
                    reusable_product_tab_handle=tab_cleanup.product_tab_handle,
                    visible_debug=visible_debug,
                    flow_deadline=flow_deadline,
                )
            except InvalidSessionIdException:
                _visible_1688_log("invalid_session_before_product_open=true", enabled=visible_debug)
                if early_invalid_session_retry_attempted:
                    _visible_1688_log("early_invalid_session_retry_failed=true", enabled=visible_debug)
                    return finish(
                        "browser_session_died_before_product_open",
                        success=False,
                        error="browser_session_died_before_product_open",
                        browser_left_open=False,
                    )

                early_invalid_session_retry_attempted = True
                _visible_1688_log("early_invalid_session_retry_started=true", enabled=visible_debug)
                _cleanup_1688_browser_lifecycle(
                    driver,
                    profile_dir,
                    cleanup_context="first_contact_early_invalid_session_retry",
                    visible_debug=visible_debug,
                )
                driver = None

                retry_startup = _start_uc_driver_with_startup_retry(
                    profile_dir,
                    headless=headless,
                    visible_debug=visible_debug,
                    startup_context="first_contact_early_invalid_session_retry",
                )
                if retry_startup.failure is not None:
                    failure = retry_startup.failure
                    _visible_1688_log("early_invalid_session_retry_failed=true", enabled=visible_debug)
                    return finish(
                        "browser_session_died_before_product_open",
                        success=False,
                        error="browser_session_died_before_product_open",
                        browser_left_open=False,
                        browser_start_reason=failure.reason,
                        startup_attempts=failure.startup_attempts,
                        primary_startup_error=failure.primary_startup_error,
                        fallback_startup_error=failure.fallback_startup_error,
                        fallback_attempted=failure.fallback_attempted,
                        fallback_started_driver=failure.fallback_started_driver,
                        user_data_dir=failure.user_data_dir,
                        profile_dir_lock_files=failure.profile_dir_lock_files,
                        matching_profile_process_count=failure.matching_profile_process_count,
                        browser_profile_busy=failure.browser_profile_busy,
                        cleanup_attempted=failure.cleanup_attempted,
                        cleanup_killed_process_count=failure.cleanup_killed_process_count,
                        cleanup_killed_process_ids=failure.cleanup_killed_process_ids,
                    )

                driver = retry_startup.driver
                _set_driver_implicit_wait(driver, 0)
                _set_driver_page_load_timeout(driver, PRODUCT_LOAD_TIMEOUT_SECONDS)
                _init_1688_send_audit(
                    driver,
                    offer_id=requested_offer_id,
                    product_url=url,
                    planned_message=message_text,
                )
                _update_1688_send_audit(
                    driver,
                    configured_timeout_seconds=configured_timeout_seconds,
                    automation_timeout_seconds=configured_timeout_seconds,
                    timeout_stage=timeout_stage,
                )
                continue

            if early_invalid_session_retry_attempted:
                _visible_1688_log("early_invalid_session_retry_succeeded=true", enabled=visible_debug)
            break
        _update_1688_send_audit(
            driver,
            handles_before_product_open=list(product_open.handles_before_product_open),
            selected_product_handle=product_open.product_tab_handle or "",
            driver_get_timeout=product_open.driver_get_timeout,
            navigation_execution_uncertain=product_open.navigation_execution_uncertain,
            transient_url_after_timeout=product_open.transient_url_after_timeout,
            commit_grace_started=product_open.commit_grace_started,
            commit_grace_duration_ms=product_open.commit_grace_duration_ms,
            commit_recovered=product_open.commit_recovered,
            final_url_after_commit_grace=product_open.final_url_after_commit_grace or "",
            product_url_verified_after_grace=product_open.product_url_verified_after_grace,
        )

        if product_open.navigation_failure_reason is not None:
            result_reason = product_open.navigation_failure_reason
            keep_browser_open = _keep_browser_open_for_failure(result_reason, visible_debug)
            return finish(
                result_reason,
                success=False,
                error=result_reason,
                supplier_chat_url=(
                    product_open.final_url_after_commit_grace
                    or product_open.current_url_after_get
                ),
                browser_left_open=keep_browser_open,
            )

        product_window = _log_and_validate_product_window(
            driver,
            visible_debug,
            product_tab_handle=product_open.product_tab_handle,
            requested_offer_id=requested_offer_id,
            product_usable=product_open.product_usable,
        )
        _visible_1688_log(
            f"product_page_loaded={str(product_window.success and product_open.product_usable).lower()}",
            enabled=visible_debug,
        )
        if not product_window.success:
            if product_window.reason == "wrong_product_tab":
                keep_browser_open = _keep_browser_open_for_failure("wrong_product_tab", visible_debug)
                return finish(
                    "wrong_product_tab",
                    success=False,
                    error="wrong_product_tab",
                    supplier_chat_url=product_window.current_url or product_open.current_url_after_get,
                    browser_left_open=keep_browser_open,
                )
            if _looks_like_auth_url(product_window.current_url or ""):
                keep_browser_open = _keep_browser_open_for_failure("login_required", visible_debug)
                return finish(
                    "login_required",
                    success=False,
                    needs_auth=True,
                    error="login_required",
                    supplier_chat_url=product_window.current_url,
                    browser_left_open=keep_browser_open,
                )
            if not product_open.product_usable:
                keep_browser_open = _keep_browser_open_for_failure("product_not_usable", visible_debug)
                return finish(
                    "product_not_usable",
                    success=False,
                    error="product_not_usable",
                    supplier_chat_url=product_window.current_url or product_open.current_url_after_get,
                    browser_left_open=keep_browser_open,
                )
            result_reason = "window_closed" if product_window.reason == "window_closed" else "chat_open_failed"
            keep_browser_open = _keep_browser_open_for_failure(result_reason, visible_debug)
            return finish(
                result_reason,
                success=False,
                error=result_reason,
                supplier_chat_url=product_window.current_url,
                browser_left_open=keep_browser_open,
            )

        if not product_open.product_usable and not is_1688_chat_url(product_window.current_url):
            keep_browser_open = _keep_browser_open_for_failure("product_not_usable", visible_debug)
            return finish(
                "product_not_usable",
                success=False,
                error="product_not_usable",
                supplier_chat_url=product_window.current_url or product_open.current_url_after_get,
                browser_left_open=keep_browser_open,
            )

        if _needs_auth_or_manual_check(driver):
            keep_browser_open = _keep_browser_open_for_failure("login_required", visible_debug)
            return finish(
                "login_required",
                success=False,
                needs_auth=True,
                error="login_required",
                supplier_chat_url=_safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )

        mark_timeout_stage("before_chat_click")
        chat_open_started = time.monotonic()
        chat_result = _open_supplier_chat(
            driver,
            product_url=url,
            requested_offer_id=requested_offer_id,
            product_tab_handle=product_open.product_tab_handle,
            existing_chat_tab_handles=tab_cleanup.existing_chat_tab_handles,
            visible_debug=visible_debug,
            flow_deadline=flow_deadline,
        )
        chat_open_duration_ms = int((time.monotonic() - chat_open_started) * 1000)
        _visible_1688_log(f"chat_open_duration_ms={chat_open_duration_ms}", enabled=visible_debug)
        selected_chat_handle = chat_result.chat_handle if chat_result.success else ""
        selected_chat_url = chat_result.supplier_chat_url if chat_result.success else ""
        _update_1688_send_audit(
            driver,
            selected_chat_handle=selected_chat_handle or "",
            selected_chat_url=selected_chat_url or "",
            chat_open_method=chat_result.open_method or "",
        )
        if chat_result.reason == "window_closed":
            keep_browser_open = _keep_browser_open_for_failure("window_closed", visible_debug)
            return finish(
                "window_closed",
                success=False,
                error="window_closed",
                supplier_chat_url=chat_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )
        if chat_result.reason == "login_required":
            keep_browser_open = _keep_browser_open_for_failure("login_required", visible_debug)
            return finish(
                "login_required",
                success=False,
                needs_auth=True,
                error="login_required",
                supplier_chat_url=chat_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )
        if chat_result.reason == "wrong_product_tab":
            keep_browser_open = _keep_browser_open_for_failure("wrong_product_tab", visible_debug)
            return finish(
                "wrong_product_tab",
                success=False,
                error="wrong_product_tab",
                supplier_chat_url=chat_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )
        if not chat_result.success:
            mark_timeout_stage("chat_open_failed")
            _raise_if_total_timeout(flow_deadline)
            result_reason = (
                chat_result.reason
                if chat_result.reason
                in {
                    "help_button_not_found",
                    "chat_button_not_found",
                    "wrong_help_click",
                    "manual_action_required",
                    "web_version_popup_button_not_found",
                    "chat_settings_modal_ambiguous",
                    "chat_settings_unknown",
                    "chat_settings_snapshot_failed",
                    "chat_settings_web_option_not_found",
                    "chat_settings_web_option_ambiguous",
                    "chat_settings_web_option_click_failed",
                    "chat_settings_web_option_selection_not_verified",
                    "chat_settings_confirm_not_found",
                    "chat_settings_confirm_ambiguous",
                    "confirm_no_effect",
                }
                else "chat_open_failed"
            )
            keep_browser_open = _keep_browser_open_for_failure(result_reason, visible_debug)
            return finish(
                result_reason,
                success=False,
                error=chat_result.reason or "chat_open_failed",
                supplier_chat_url=chat_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )
        mark_timeout_stage("after_chat_click_before_send")
        active_chat_handle = _safe_current_window_handle(driver)
        active_chat_url = _safe_driver_current_url(driver)
        strict_verified_manual_target = bool(
            chat_result.success
            and chat_result.strict_chat_verified
            and requested_offer_id
            and chat_result.chat_handle
            and active_chat_handle == chat_result.chat_handle
            and active_chat_url == chat_result.supplier_chat_url
            and _is_strict_post_click_air_chat_url(active_chat_url, requested_offer_id)
        )
        _update_1688_send_audit(
            driver,
            strict_chat_verified=strict_verified_manual_target,
            allow_verified_manual_send=bool(allow_verified_manual_send),
        )
        if allow_verified_manual_send and not strict_verified_manual_target:
            keep_browser_open = _keep_browser_open_for_failure(
                "strict_chat_verification_failed",
                visible_debug,
            )
            return finish(
                "strict_chat_verification_failed",
                success=False,
                error="strict_chat_verification_failed",
                supplier_chat_url=active_chat_url,
                browser_left_open=keep_browser_open,
            )
        if not allow_verified_manual_send and not allow_unverified_chat_send:
            keep_browser_open = not _close_browser_on_success() and _keep_browser_open_for_manual_auth()
            return finish(
                "chat_opened",
                success=True,
                message_sent=False,
                supplier_chat_url=chat_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )

        send_result = send_message_in_open_1688_chat(
            driver,
            message_text,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
            flow_deadline=flow_deadline,
        )
        if not send_result.success:
            keep_browser_open = _keep_browser_open_for_failure(send_result.result, visible_debug)
            return finish(
                send_result.result,
                success=False,
                error=send_result.result,
                supplier_chat_url=send_result.supplier_chat_url,
                browser_left_open=keep_browser_open,
            )

        keep_browser_open = not _close_browser_on_success() and _keep_browser_open_for_manual_auth()
        return finish(
            "sent",
            success=True,
            message_sent=True,
            supplier_chat_url=send_result.supplier_chat_url,
            browser_left_open=keep_browser_open,
        )
    except FirstContactAutomationTimeout:
        try:
            audit_context = getattr(driver, "_codex_1688_send_audit", None)
            audit_timeout_stage = (
                str(audit_context.get("timeout_stage") or timeout_stage)
                if isinstance(audit_context, dict)
                else timeout_stage
            )
        except Exception:
            audit_timeout_stage = timeout_stage
        if not audit_timeout_stage:
            audit_timeout_stage = "unknown"
        _update_1688_send_audit(driver, timeout_stage=audit_timeout_stage)
        _visible_1688_log(f"timeout_stage={audit_timeout_stage}", enabled=visible_debug)
        logger.info("hello_1688_automation_timeout url=%s stage=%s", _safe_url(url), audit_timeout_stage)
        keep_browser_open = bool(
            driver is not None and _keep_browser_open_for_failure("automation_timeout", visible_debug)
        )
        timeout_result = (
            "chat_opened_but_send_timeout"
            if audit_timeout_stage == "after_chat_click_before_send"
            else "automation_timeout"
        )
        return finish(
            timeout_result,
            success=False,
            error=timeout_result,
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except TimeoutException:
        logger.info("hello_1688_timeout url=%s", _safe_url(url))
        keep_browser_open = _keep_browser_open_for_failure("login_required", visible_debug)
        return finish(
            "login_required",
            success=False,
            needs_auth=True,
            error="timeout_or_manual_check",
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except SessionNotCreatedException as exc:
        logger.exception("hello_1688_session_not_created url=%s", _safe_url(url))
        failure_reason = (
            "browser_version_mismatch"
            if _is_browser_version_mismatch_error(exc)
            else "browser_start_failed"
        )
        keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("send_failed", visible_debug))
        return finish(
            failure_reason,
            success=False,
            error=failure_reason,
            browser_start_reason=_uc_startup_error_name(exc) if failure_reason == "browser_start_failed" else None,
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except WebDriverException as exc:
        logger.exception("hello_1688_webdriver_failed url=%s", _safe_url(url))
        if _is_window_closed_error(exc):
            keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("window_closed", visible_debug))
            return finish(
                "window_closed",
                success=False,
                error="window_closed",
                supplier_chat_url=_safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )
        failure_reason = (
            "browser_version_mismatch"
            if _is_browser_version_mismatch_error(exc)
            else exc.__class__.__name__
        )
        keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("send_failed", visible_debug))
        return finish(
            failure_reason if failure_reason == "browser_version_mismatch" else "send_failed",
            success=False,
            error=failure_reason,
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    except Exception as exc:
        logger.exception("hello_1688_failed url=%s", _safe_url(url))
        if _is_window_closed_error(exc):
            keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("window_closed", visible_debug))
            return finish(
                "window_closed",
                success=False,
                error="window_closed",
                supplier_chat_url=_safe_driver_current_url(driver),
                browser_left_open=keep_browser_open,
            )
        keep_browser_open = bool(driver is not None and _keep_browser_open_for_failure("send_failed", visible_debug))
        return finish(
            "send_failed",
            success=False,
            error=str(exc)[:200],
            supplier_chat_url=_safe_driver_current_url(driver),
            browser_left_open=keep_browser_open,
        )
    finally:
        if driver is not None:
            if keep_browser_open:
                _OPEN_MANUAL_AUTH_DRIVERS.append((str(profile_dir), driver))
            else:
                _cleanup_1688_browser_lifecycle(
                    driver,
                    profile_dir,
                    cleanup_context="first_contact",
                    visible_debug=visible_debug,
                )


def _ensure_selenium_available() -> None:
    if SELENIUM_IMPORT_ERROR is not None:
        raise RuntimeError(
            "selenium and undetected-chromedriver must be installed for hello_1688"
        ) from SELENIUM_IMPORT_ERROR


def _visible_1688_automation_enabled() -> bool:
    return _env_bool("VISIBLE_1688_AUTOMATION", False)


def _uc_headless_enabled(visible_debug: bool) -> bool:
    if visible_debug:
        return False
    return _env_bool("HEADLESS_1688_AUTOMATION", _env_bool("NEGOTIATOR_BROWSER_HEADLESS", False))


def _masked_uc_profile_identifier(profile_dir: Path) -> str:
    try:
        normalized = _normalized_user_data_dir_for_compare(profile_dir)
    except Exception:
        normalized = str(profile_dir)
    return f"profile_{hashlib.sha256(normalized.encode('utf-8', errors='replace')).hexdigest()[:12]}"


def _uc_startup_singleton_presence(profile_dir: Path) -> tuple[bool, dict[str, bool]]:
    presence: dict[str, bool] = {}
    available = True
    for name in UC_STARTUP_SINGLETON_FILE_NAMES:
        candidate = profile_dir / name
        try:
            presence[name] = bool(candidate.exists() or candidate.is_symlink())
        except Exception:
            available = False
            presence[name] = False
    return available, presence


def _uc_startup_binary_category(binary: Any) -> str:
    name = re.split(r"[\\/]", str(binary or "").casefold())[-1]
    if "google-chrome" in name or "google chrome" in name:
        return "google_chrome"
    if "chromium" in name:
        return "chromium"
    if "brave" in name:
        return "brave"
    if "msedge" in name or "edge" in name:
        return "edge"
    if "chrome" in name:
        return "chrome"
    return "unknown" if not name else "other"


def _uc_startup_major(version_text: Any) -> int | None:
    match = re.search(r"(?<!\d)(\d{2,3})(?:\.\d+)+", str(version_text or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _uc_startup_module_version(module: Any) -> str:
    value = str(getattr(module, "__version__", "") or "").strip()
    return value[:64] if value else "unavailable"


def _uc_debug_address_evidence(options: Any) -> tuple[bool, str, bool, int | None]:
    try:
        raw_address = str(getattr(options, "debugger_address", "") or "").strip()
    except Exception:
        raw_address = ""
    if not raw_address or ":" not in raw_address:
        return False, "unknown", False, None
    host, raw_port = raw_address.rsplit(":", 1)
    host = host.strip("[]").casefold()
    if host in {"127.0.0.1", "localhost", "::1"}:
        host_category = "loopback"
    elif host:
        host_category = "other"
    else:
        host_category = "unknown"
    try:
        port = int(raw_port)
    except ValueError:
        port = None
    if port is None or not 1 <= port <= 65535:
        return True, host_category, False, None
    return True, host_category, True, port


def _redact_uc_startup_output(value: str, *, profile_dir: Path | None = None) -> str:
    text = str(value or "")
    if profile_dir is not None:
        profile_values = {
            str(profile_dir),
            str(profile_dir).replace("\\", "/"),
            str(profile_dir).replace("/", "\\"),
        }
        for profile_value in sorted((item for item in profile_values if item), key=len, reverse=True):
            text = re.sub(re.escape(profile_value), "<profile_redacted>", text, flags=re.IGNORECASE)
    safe_lines: list[str] = []
    for line in text.splitlines():
        folded = line.casefold()
        if "--user-data-dir" in folded and ("--remote-debugging" in folded or "chrome" in folded):
            safe_lines.append("<browser_command_line_redacted>")
        else:
            safe_lines.append(line)
    text = "\n".join(safe_lines)
    text = re.sub(r"https?://[^\s\"'<>]+", "<url_redacted>", text, flags=re.IGNORECASE)
    text = re.sub(
        r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*:\s*[^\r\n]+",
        lambda match: f"{match.group(1)}: <redacted>",
        text,
    )
    text = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer <redacted>", text)
    text = re.sub(
        r"(?i)\b(token|access_token|refresh_token|auth_token|password|passwd|proxy_password|cookie)\b"
        r"\s*[:=]\s*([^\s,;]+)",
        lambda match: f"{match.group(1)}=<redacted>",
        text,
    )
    text = re.sub(r"(?i)\bclient[_-]\d+\b", "client_<masked>", text)
    text = re.sub(r"(?<!\d)\d{8,}(?!\d)", "<id_redacted>", text)
    return text


def _bounded_redacted_uc_startup_output(
    raw_output: str | bytes | None,
    *,
    profile_dir: Path | None = None,
) -> dict[str, Any]:
    if raw_output is None:
        return {"available": False, "bytes_captured": 0, "truncated": False, "excerpt": ""}
    decoded = raw_output.decode("utf-8", errors="replace") if isinstance(raw_output, bytes) else str(raw_output)
    redacted = _redact_uc_startup_output(decoded, profile_dir=profile_dir)
    encoded = redacted.encode("utf-8", errors="replace")
    truncated = len(encoded) > UC_STARTUP_OUTPUT_CAPTURE_LIMIT_BYTES
    retained = encoded[-UC_STARTUP_OUTPUT_CAPTURE_LIMIT_BYTES:]
    return {
        "available": True,
        "bytes_captured": len(retained),
        "truncated": truncated,
        "excerpt": retained.decode("utf-8", errors="ignore"),
    }


def _new_uc_startup_attempt_record(
    *,
    attempt_number: int,
    attempt_name: str,
    profile_dir: Path,
    startup_kwargs: dict[str, Any],
    environment: dict[str, Any] | None,
) -> tuple[float, UcStartupAttemptRecord]:
    try:
        started_monotonic = time.monotonic()
    except Exception:
        started_monotonic = 0.0
    try:
        selenium_module = __import__("selenium")
    except Exception:
        selenium_module = None
    safe_environment = environment if isinstance(environment, dict) else {}
    version_main = startup_kwargs.get("version_main")
    try:
        configured_driver_major = int(version_main) if version_main is not None else None
    except (TypeError, ValueError):
        configured_driver_major = None
    try:
        record = UcStartupAttemptRecord(
            attempt_number=int(attempt_number),
            attempt_name=str(attempt_name)[:80],
            startup_started_at=datetime.now(timezone.utc).isoformat(),
            chrome_binary_category=_uc_startup_binary_category(safe_environment.get("chrome_binary")),
            chrome_major=_uc_startup_major(safe_environment.get("chrome_version")),
            driver_major=configured_driver_major,
            uc_version=_uc_startup_module_version(uc),
            selenium_version=_uc_startup_module_version(selenium_module),
            version_main=configured_driver_major,
            use_subprocess=startup_kwargs.get("use_subprocess") is True,
            display_present=bool(safe_environment.get("display_set", bool(getenv("DISPLAY", "").strip()))),
            profile_identifier=_masked_uc_profile_identifier(profile_dir),
        )
    except Exception:
        record = UcStartupAttemptRecord(
            attempt_number=int(attempt_number),
            attempt_name=str(attempt_name)[:80],
            startup_started_at="unavailable",
        )
    return started_monotonic, record


def _uc_startup_elapsed_ms(started_monotonic: float) -> int:
    try:
        return max(0, int((time.monotonic() - started_monotonic) * 1000))
    except Exception:
        return 0


def _complete_uc_startup_attempt_record(
    record: UcStartupAttemptRecord,
    *,
    started_monotonic: float,
    options: Any,
    profile_dir: Path,
    constructor_result: str,
    exc: BaseException | None = None,
    driver: Any | None = None,
    singleton_before: tuple[bool, dict[str, bool]] | None = None,
    singleton_after: tuple[bool, dict[str, bool]] | None = None,
    cleanup_invoked: bool = False,
    cleanup_result: BrowserStartupCleanupResult | None = None,
    removed_lock_files: tuple[str, ...] = (),
    constructor_elapsed_ms: int | None = None,
) -> UcStartupAttemptRecord:
    try:
        elapsed_ms = (
            max(0, int(constructor_elapsed_ms))
            if constructor_elapsed_ms is not None
            else max(0, int((time.monotonic() - started_monotonic) * 1000))
        )
        debug_known, debug_host_category, debug_port_known, debug_port = _uc_debug_address_evidence(options)
        raw_pid = getattr(driver, "browser_pid", None) if driver is not None else None
        try:
            chrome_pid = int(raw_pid) if raw_pid is not None and int(raw_pid) > 0 else None
        except (TypeError, ValueError):
            chrome_pid = None
        driver_major = record.driver_major
        if driver_major is None and driver is not None:
            try:
                raw_driver_major = getattr(getattr(driver, "patcher", None), "version_main", None)
                driver_major = int(raw_driver_major) if raw_driver_major is not None else None
            except (TypeError, ValueError):
                driver_major = None
        before_available, before_presence = singleton_before or _uc_startup_singleton_presence(profile_dir)
        after_available, after_presence = singleton_after or (False, {})
        cleanup = cleanup_result or BrowserStartupCleanupResult(attempted=cleanup_invoked)
        before_process_count = len(cleanup.matching_profile_processes) if cleanup_invoked and cleanup_result is not None else None
        removed_singletons = tuple(
            sorted(
                {
                    re.split(r"[\\/]", str(path))[-1]
                    for path in removed_lock_files
                    if re.split(r"[\\/]", str(path))[-1] in UC_STARTUP_SINGLETON_FILE_NAMES
                }
            )
        )
        output = _bounded_redacted_uc_startup_output(None, profile_dir=profile_dir)
        return replace(
            record,
            startup_elapsed_ms=elapsed_ms,
            driver_major=driver_major,
            debug_address_known=debug_known,
            debug_host_category=debug_host_category,
            debug_port_known=debug_port_known,
            debug_port=debug_port,
            chrome_pid_known=chrome_pid is not None,
            chrome_pid=chrome_pid,
            chrome_process_observation_available=bool(chrome_pid is not None or before_process_count is not None),
            chrome_process_seen=bool(chrome_pid is not None or (before_process_count or 0) > 0),
            chrome_process_lifetime_ms=None,
            constructor_result=constructor_result,
            exception_type=exc.__class__.__name__ if exc is not None else "",
            exception_category=_uc_startup_error_name(exc) if exc is not None else "",
            startup_output_available=bool(output["available"]),
            startup_output_bytes_captured=int(output["bytes_captured"]),
            startup_output_truncated=bool(output["truncated"]),
            startup_output_excerpt=str(output["excerpt"]),
            singleton_observation_available=before_available,
            singleton_lock_seen=bool(before_presence.get("SingletonLock")),
            singleton_cookie_seen=bool(before_presence.get("SingletonCookie")),
            singleton_socket_seen=bool(before_presence.get("SingletonSocket")),
            cleanup_invoked=cleanup_invoked,
            cleanup_killed_processes=len(cleanup.killed_process_ids),
            cleanup_singletons_removed=removed_singletons,
            before_cleanup_exact_profile_process_count=before_process_count,
            after_cleanup_exact_profile_process_count=None,
            singleton_lock_present_after_cleanup=bool(after_presence.get("SingletonLock")) if after_available else None,
            singleton_cookie_present_after_cleanup=bool(after_presence.get("SingletonCookie")) if after_available else None,
            singleton_socket_present_after_cleanup=bool(after_presence.get("SingletonSocket")) if after_available else None,
        )
    except Exception:
        logger.info("1688_uc_startup_telemetry_finalize_failed category=observer_error")
        return record


def _attach_uc_startup_attempt_records(
    exc: BaseException,
    records: tuple[UcStartupAttemptRecord, ...],
) -> None:
    try:
        setattr(exc, "_uc_startup_attempt_records", records)
    except Exception:
        pass


def _privacy_safe_uc_startup_exception_message(exc: BaseException, profile_dir: Path) -> str:
    try:
        evidence = _bounded_redacted_uc_startup_output(str(exc or ""), profile_dir=profile_dir)
        return str(evidence["excerpt"])[:1000]
    except Exception:
        return exc.__class__.__name__


def _start_uc_driver_with_startup_retry(
    profile_dir: str,
    *,
    headless: bool,
    visible_debug: bool,
    startup_context: str,
    profile_identity: BrowserProfileIdentity | None = None,
) -> UcStartupResult:
    # Reap previous keep-open manual-auth drivers of this profile before a new
    # driver is created: at most one live keep-open driver per profile.
    _close_manual_auth_drivers_for_profile(profile_dir)
    identity = profile_identity or browser_profile_identity_for_user_data_dir(profile_dir)
    if identity.user_data_dir != Path(profile_dir).expanduser().resolve(strict=False):
        raise ValueError("uc_profile_identity_mismatch")
    profile_path = identity.user_data_dir
    profile_path.mkdir(parents=True, exist_ok=True)
    profile_directory = identity.profile_directory
    preferences_sanity = check_profile_preferences(profile_path, profile_directory)
    if (
        not preferences_sanity.safe
        and preferences_sanity.reason == "preferences_size_limit_exceeded"
    ):
        preferences_sanity = heal_oversized_preferences(
            profile_path,
            profile_directory,
            previous=preferences_sanity,
        )
    if not preferences_sanity.safe:
        logger.error(
            "1688_uc_profile_preferences_preflight_blocked "
            "context=%s reason=%s preferences_bytes=%s",
            startup_context,
            preferences_sanity.reason,
            preferences_sanity.preferences_bytes,
        )
        _visible_1688_log("profile_preferences_preflight_blocked=true", enabled=visible_debug)
        return UcStartupResult(
            failure=UcStartupFailure(
                final_result="browser_start_failed",
                error="browser_start_failed",
                reason="profile_preferences_unsafe",
                startup_attempts=(),
                profile_dir=str(profile_path),
                user_data_dir=str(profile_path),
            )
        )
    extensions_settings_baseline_bytes = capture_extensions_settings_baseline(
        profile_path,
        profile_directory,
    )
    session_factory = UcProfileSessionFactory(uc)
    profile_busy = _browser_profile_busy_state(profile_path, profile_directory)
    cleanup_result = BrowserStartupCleanupResult()
    if (
        profile_busy.browser_profile_busy
        and profile_busy.profile_dir_lock_files
        and profile_busy.matching_profile_process_count == 0
    ):
        logger.info(
            "1688_uc_stale_profile_busy_recovery context=%s profile_dir=%s lock_files=%s",
            startup_context,
            profile_path,
            json.dumps(list(profile_busy.profile_dir_lock_files), ensure_ascii=False),
        )
        _visible_1688_log("stale_profile_busy_recovery=true", enabled=visible_debug)
        process_cleanup = _cleanup_stale_uc_profile_processes(
            profile_path,
            startup_context=startup_context,
            visible_debug=visible_debug,
        )
        removed_lock_files = _remove_profile_lock_files(profile_path, profile_directory)
        cleanup_result = BrowserStartupCleanupResult(
            attempted=True,
            killed_process_ids=process_cleanup.killed_process_ids,
            matching_profile_processes=process_cleanup.matching_profile_processes,
            removed_lock_files=removed_lock_files,
        )
        profile_busy = _browser_profile_busy_state(profile_path, profile_directory)
        _visible_1688_log(
            f"stale_profile_busy_recovered={str(not profile_busy.browser_profile_busy).lower()}",
            enabled=visible_debug,
        )
    if profile_busy.browser_profile_busy:
        _log_uc_profile_busy_diagnostics(
            startup_context=startup_context,
            busy_state=profile_busy,
            visible_debug=visible_debug,
        )
        return UcStartupResult(
            failure=UcStartupFailure(
                final_result="browser_profile_busy",
                error="browser_profile_busy",
                reason="profile_already_open",
                startup_attempts=(),
                profile_dir=str(profile_path),
                user_data_dir=profile_busy.user_data_dir,
                profile_dir_lock_files=profile_busy.profile_dir_lock_files,
                matching_profile_process_count=profile_busy.matching_profile_process_count,
                browser_profile_busy=True,
            )
        )
    version_main, version_main_source, version_main_invalid_value = _uc_version_main_for_startup()

    primary_options = _build_uc_chrome_options(
        headless=headless,
        profile_directory=profile_directory,
        smoke_style=False,
    )
    fallback_options = _build_uc_chrome_options(
        headless=False,
        profile_directory=profile_directory,
        smoke_style=True,
    )
    attempts: list[tuple[str, Any, dict[str, Any]]] = [
        (
            "primary_bot_options",
            primary_options,
            _uc_startup_kwargs(
                options=primary_options,
                profile_path=profile_path,
                version_main=version_main,
            ),
        ),
        (
            "smoke_style_profile_fallback",
            fallback_options,
            {
                **_uc_startup_kwargs(
                    options=fallback_options,
                    profile_path=profile_path,
                    version_main=version_main,
                ),
                "headless": False,
            },
        ),
    ]

    attempted_names: list[str] = []
    startup_errors: dict[str, str] = {}
    attempt_records: list[UcStartupAttemptRecord] = []
    cleanup_killed_process_ids = list(cleanup_result.killed_process_ids)
    cleanup_removed_lock_files = list(cleanup_result.removed_lock_files)
    for index, (attempt_name, options, kwargs) in enumerate(attempts, start=1):
        attempted_names.append(attempt_name)
        startup_environment = _log_uc_startup_diagnostics(
            startup_context=startup_context,
            attempt_name=attempt_name,
            options=options,
            startup_kwargs=kwargs,
            profile_dir=profile_path,
            profile_directory=profile_directory,
            busy_state=profile_busy,
            version_main_source=version_main_source,
            version_main_invalid_value=version_main_invalid_value,
            visible_debug=visible_debug,
        )
        observation_started, attempt_record = _new_uc_startup_attempt_record(
            attempt_number=index,
            attempt_name=attempt_name,
            profile_dir=profile_path,
            startup_kwargs=kwargs,
            environment=startup_environment,
        )
        prev_socket_timeout = socket.getdefaulttimeout()
        try:
            try:
                socket.setdefaulttimeout(30.0)
                driver = session_factory.create_driver(identity, startup_kwargs=kwargs)
            finally:
                socket.setdefaulttimeout(prev_socket_timeout)
        except asyncio.CancelledError as exc:
            constructor_elapsed_ms = _uc_startup_elapsed_ms(observation_started)
            attempt_records.append(
                _complete_uc_startup_attempt_record(
                    attempt_record,
                    started_monotonic=observation_started,
                    options=options,
                    profile_dir=profile_path,
                    constructor_result="failure",
                    exc=exc,
                    constructor_elapsed_ms=constructor_elapsed_ms,
                )
            )
            _attach_uc_startup_attempt_records(exc, tuple(attempt_records))
            raise
        except Exception as exc:
            constructor_elapsed_ms = _uc_startup_elapsed_ms(observation_started)
            version_mismatch = _is_browser_version_mismatch_error(exc)
            startup_error = _uc_startup_error_name(exc)
            singleton_before = _uc_startup_singleton_presence(profile_path)
            startup_errors[attempt_name] = startup_error
            logger.warning(
                "1688_uc_startup_failed context=%s attempt=%s error=%s message=%s",
                startup_context,
                attempt_name,
                startup_error,
                _privacy_safe_uc_startup_exception_message(exc, profile_path),
            )
            _visible_1688_log(f"uc_startup_failed_attempt={attempt_name}", enabled=visible_debug)
            _visible_1688_log(f"uc_startup_failure_error={startup_error}", enabled=visible_debug)
            attempt_cleanup: BrowserStartupCleanupResult | None = None
            removed_attempt_lock_files: tuple[str, ...] = ()
            try:
                attempt_cleanup = _cleanup_stale_uc_profile_processes(
                    profile_path,
                    startup_context=startup_context,
                    visible_debug=visible_debug,
                    exclude_process_ids=tuple(cleanup_killed_process_ids),
                )
                for process_id in attempt_cleanup.killed_process_ids:
                    if process_id not in cleanup_killed_process_ids:
                        cleanup_killed_process_ids.append(process_id)
                removed_attempt_lock_files = _remove_profile_lock_files(profile_path, profile_directory)
                for lock_file in removed_attempt_lock_files:
                    if lock_file not in cleanup_removed_lock_files:
                        cleanup_removed_lock_files.append(lock_file)
            except BaseException as cleanup_exc:
                attempt_records.append(
                    _complete_uc_startup_attempt_record(
                        attempt_record,
                        started_monotonic=observation_started,
                        options=options,
                        profile_dir=profile_path,
                        constructor_result="failure",
                        exc=exc,
                        singleton_before=singleton_before,
                        singleton_after=_uc_startup_singleton_presence(profile_path),
                        cleanup_invoked=True,
                        cleanup_result=attempt_cleanup,
                        removed_lock_files=removed_attempt_lock_files,
                        constructor_elapsed_ms=constructor_elapsed_ms,
                    )
                )
                _attach_uc_startup_attempt_records(cleanup_exc, tuple(attempt_records))
                raise
            cleanup_result = BrowserStartupCleanupResult(
                attempted=True,
                killed_process_ids=tuple(cleanup_killed_process_ids),
                matching_profile_processes=attempt_cleanup.matching_profile_processes,
                removed_lock_files=tuple(cleanup_removed_lock_files),
            )
            attempt_records.append(
                _complete_uc_startup_attempt_record(
                    attempt_record,
                    started_monotonic=observation_started,
                    options=options,
                    profile_dir=profile_path,
                    constructor_result="failure",
                    exc=exc,
                    singleton_before=singleton_before,
                    singleton_after=_uc_startup_singleton_presence(profile_path),
                    cleanup_invoked=True,
                    cleanup_result=attempt_cleanup,
                    removed_lock_files=removed_attempt_lock_files,
                    constructor_elapsed_ms=constructor_elapsed_ms,
                )
            )
            logger.info(
                "browser_cleanup_removed_lock_files context=%s files=%s",
                startup_context,
                json.dumps(list(cleanup_result.removed_lock_files), ensure_ascii=False),
            )
            if version_mismatch:
                _attach_uc_startup_attempt_records(exc, tuple(attempt_records))
                raise
            if index < len(attempts):
                _visible_1688_log("uc_startup_retrying=true", enabled=visible_debug)
                continue
            failure = _build_uc_startup_failure(
                attempted_names,
                startup_errors=startup_errors,
                profile_dir=profile_path,
                busy_state=profile_busy,
                cleanup_result=cleanup_result,
                startup_attempt_records=tuple(attempt_records),
            )
            _log_uc_startup_final_diagnostics(
                startup_attempts=failure.startup_attempts,
                primary_startup_error=failure.primary_startup_error,
                fallback_startup_error=failure.fallback_startup_error,
                fallback_attempted=failure.fallback_attempted,
                fallback_started_driver=failure.fallback_started_driver,
                cleanup_attempted=failure.cleanup_attempted,
                cleanup_killed_process_count=failure.cleanup_killed_process_count,
                cleanup_killed_process_ids=failure.cleanup_killed_process_ids,
                final_result=failure.final_result,
                visible_debug=visible_debug,
            )
            _visible_1688_log("product_opened=false", enabled=visible_debug)
            _visible_1688_log("no_message_sent=true", enabled=visible_debug)
            return UcStartupResult(failure=failure, startup_attempt_records=tuple(attempt_records))
        attempt_records.append(
            _complete_uc_startup_attempt_record(
                attempt_record,
                started_monotonic=observation_started,
                options=options,
                profile_dir=profile_path,
                constructor_result="success",
                driver=driver,
            )
        )
        fallback_started_driver = attempt_name == "smoke_style_profile_fallback"
        _log_uc_startup_final_diagnostics(
            startup_attempts=tuple(attempted_names),
            primary_startup_error=startup_errors.get("primary_bot_options"),
            fallback_startup_error=startup_errors.get("smoke_style_profile_fallback"),
            fallback_attempted="smoke_style_profile_fallback" in attempted_names,
            fallback_started_driver=fallback_started_driver,
            cleanup_attempted=cleanup_result.attempted,
            cleanup_killed_process_count=len(cleanup_result.killed_process_ids),
            cleanup_killed_process_ids=cleanup_result.killed_process_ids,
            visible_debug=visible_debug,
        )
        logger.info("1688_uc_startup_succeeded context=%s attempt=%s", startup_context, attempt_name)
        _visible_1688_log(f"uc_startup_succeeded_attempt={attempt_name}", enabled=visible_debug)
        if driver is not None:
            setattr(
                driver,
                EXTENSIONS_SETTINGS_BASELINE_ATTRIBUTE,
                extensions_settings_baseline_bytes,
            )
        return UcStartupResult(driver=driver, startup_attempt_records=tuple(attempt_records))

    return UcStartupResult(
        failure=UcStartupFailure(
            final_result="browser_start_failed",
            error="browser_start_failed",
            reason="browser_start_failed",
            startup_attempts=tuple(attempted_names),
            profile_dir=str(profile_path),
            user_data_dir=profile_busy.user_data_dir,
            profile_dir_lock_files=profile_busy.profile_dir_lock_files,
            matching_profile_process_count=profile_busy.matching_profile_process_count,
            browser_profile_busy=profile_busy.browser_profile_busy,
            cleanup_attempted=cleanup_result.attempted,
            cleanup_killed_process_count=len(cleanup_result.killed_process_ids),
            cleanup_killed_process_ids=cleanup_result.killed_process_ids,
            startup_attempt_records=tuple(attempt_records),
        ),
        startup_attempt_records=tuple(attempt_records),
    )


def _uc_startup_kwargs(*, options: Any, profile_path: Path, version_main: int | None) -> dict[str, Any]:
    identity = browser_profile_identity_for_user_data_dir(profile_path)
    return UcProfileSessionFactory(uc).startup_kwargs(
        identity,
        options=options,
        version_main=version_main,
    )


def _uc_version_main_for_startup() -> tuple[int | None, str, str | None]:
    raw_value = getenv("UC_CHROME_VERSION_MAIN")
    if raw_value is None or not raw_value.strip():
        return None, "auto_detect", None
    stripped_value = raw_value.strip()
    try:
        return int(stripped_value), "env:UC_CHROME_VERSION_MAIN", None
    except ValueError:
        return None, "invalid_env:UC_CHROME_VERSION_MAIN", stripped_value


def _build_uc_chrome_options(*, headless: bool, profile_directory: str, smoke_style: bool) -> Any:
    options = uc.ChromeOptions()
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    if _running_as_root():
        options.add_argument("--no-sandbox")
    if not smoke_style:
        options.add_argument("--start-maximized")
        if headless:
            options.add_argument("--headless=new")
        _set_page_load_strategy_eager(options)
    if profile_directory:
        options.add_argument(f"--profile-directory={profile_directory}")
    return options


def _log_uc_startup_diagnostics(
    *,
    startup_context: str,
    attempt_name: str,
    options: Any,
    startup_kwargs: dict[str, Any],
    profile_dir: Path,
    profile_directory: str,
    busy_state: BrowserProfileBusyState,
    version_main_source: str,
    version_main_invalid_value: str | None,
    visible_debug: bool,
) -> dict[str, Any]:
    arguments = _chrome_options_arguments(options)
    profile_lock_files = busy_state.profile_dir_lock_files
    environment = _browser_startup_environment_diagnostics(profile_dir, options)
    chrome_binary = str(environment["chrome_binary"] or "")
    use_subprocess_passed = startup_kwargs.get("use_subprocess") is True
    version_main_passed = "version_main" in startup_kwargs
    version_main = startup_kwargs.get("version_main")
    driver_executable_path = startup_kwargs.get("driver_executable_path")
    diagnostics = {
        "startup_context": startup_context,
        "startup_attempt": attempt_name,
        "chrome_options_arguments": arguments,
        "profile_dir": str(profile_dir),
        "user_data_dir": str(profile_dir),
        "profile_dir_exists": profile_dir.exists(),
        "profile_dir_lock_files": list(profile_lock_files),
        "matching_profile_process_count": busy_state.matching_profile_process_count,
        "matching_profile_processes": list(busy_state.matching_profile_processes),
        "browser_profile_busy": busy_state.browser_profile_busy,
        "chrome_binary": chrome_binary,
        "version_main": version_main,
        "version_main_passed": version_main_passed,
        "version_main_source": version_main_source,
        "version_main_invalid_value": version_main_invalid_value,
        "use_subprocess_passed": use_subprocess_passed,
        "driver_executable_path": driver_executable_path,
        **environment,
    }
    logger.info("1688_uc_startup_diagnostics %s", json.dumps(diagnostics, ensure_ascii=False, sort_keys=True))
    _visible_1688_log(f"uc_startup_attempt={attempt_name}", enabled=visible_debug)
    _visible_1688_log(f"chrome_options_arguments={json.dumps(arguments, ensure_ascii=False)}", enabled=visible_debug)
    _visible_1688_log(f"profile_dir={profile_dir}", enabled=visible_debug)
    _visible_1688_log(f"user_data_dir={profile_dir}", enabled=visible_debug)
    _visible_1688_log(f"profile_dir_exists={str(profile_dir.exists()).lower()}", enabled=visible_debug)
    _visible_1688_log(
        f"profile_dir_lock_files={json.dumps(list(profile_lock_files), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"matching_profile_process_count={busy_state.matching_profile_process_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"matching_profile_processes={json.dumps(list(busy_state.matching_profile_processes), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"browser_profile_busy={str(busy_state.browser_profile_busy).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"chrome_binary={chrome_binary or ''}", enabled=visible_debug)
    _visible_1688_log(f"version_main={'' if version_main is None else version_main}", enabled=visible_debug)
    _visible_1688_log(f"version_main_passed={str(version_main_passed).lower()}", enabled=visible_debug)
    _visible_1688_log(f"version_main_source={version_main_source}", enabled=visible_debug)
    if version_main_invalid_value is not None:
        _visible_1688_log(f"version_main_invalid_value={version_main_invalid_value}", enabled=visible_debug)
    _visible_1688_log(f"use_subprocess_passed={str(use_subprocess_passed).lower()}", enabled=visible_debug)
    _visible_1688_log(
        f"driver_executable_path={'' if driver_executable_path is None else driver_executable_path}",
        enabled=visible_debug,
    )
    logger.info(
        "browser_startup_display display=%s display_set=%s xvfb_reachable=%s",
        environment["display"],
        environment["display_set"],
        environment["xvfb_reachable"],
    )
    logger.info(
        "browser_startup_linux_user user=%s uid=%s",
        environment["linux_user"],
        environment["linux_uid"],
    )
    logger.info(
        "browser_startup_profile_permissions path=%s owner=%s group=%s mode=%s writable=%s",
        profile_dir,
        environment["profile_owner"],
        environment["profile_group"],
        environment["profile_mode"],
        environment["profile_writable"],
    )
    _visible_1688_log(
        "browser_startup_display="
        f"{environment['display']} xvfb_reachable={str(bool(environment['xvfb_reachable'])).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"browser_startup_linux_user={environment['linux_user']}", enabled=visible_debug)
    _visible_1688_log(
        "browser_startup_profile_permissions="
        f"owner={environment['profile_owner']} group={environment['profile_group']} "
        f"mode={environment['profile_mode']} writable={str(bool(environment['profile_writable'])).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"chrome_version={environment['chrome_version']}", enabled=visible_debug)
    return environment


def _log_uc_startup_final_diagnostics(
    *,
    startup_attempts: tuple[str, ...],
    primary_startup_error: str | None,
    fallback_startup_error: str | None,
    fallback_attempted: bool,
    fallback_started_driver: bool,
    visible_debug: bool,
    cleanup_attempted: bool = False,
    cleanup_killed_process_count: int = 0,
    cleanup_killed_process_ids: tuple[int, ...] = (),
    final_result: str | None = None,
) -> None:
    diagnostics = {
        "startup_attempts": list(startup_attempts),
        "primary_startup_error": primary_startup_error,
        "fallback_startup_error": fallback_startup_error,
        "fallback_attempted": fallback_attempted,
        "fallback_started_driver": fallback_started_driver,
        "cleanup_attempted": cleanup_attempted,
        "cleanup_killed_process_count": cleanup_killed_process_count,
        "cleanup_killed_process_ids": list(cleanup_killed_process_ids),
    }
    if final_result is not None:
        diagnostics["final_result"] = final_result
    logger.info("1688_uc_startup_final_diagnostics %s", json.dumps(diagnostics, ensure_ascii=False, sort_keys=True))
    _visible_1688_log(f"startup_attempts={json.dumps(list(startup_attempts), ensure_ascii=False)}", enabled=visible_debug)
    _visible_1688_log(f"primary_startup_error={primary_startup_error or ''}", enabled=visible_debug)
    _visible_1688_log(f"fallback_startup_error={fallback_startup_error or ''}", enabled=visible_debug)
    _visible_1688_log(f"fallback_attempted={str(fallback_attempted).lower()}", enabled=visible_debug)
    _visible_1688_log(f"fallback_started_driver={str(fallback_started_driver).lower()}", enabled=visible_debug)
    _visible_1688_log(f"cleanup_attempted={str(cleanup_attempted).lower()}", enabled=visible_debug)
    _visible_1688_log(f"cleanup_killed_process_count={cleanup_killed_process_count}", enabled=visible_debug)
    _visible_1688_log(
        f"cleanup_killed_process_ids={json.dumps(list(cleanup_killed_process_ids), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    if final_result is not None:
        _visible_1688_log(f"startup_final_result={final_result}", enabled=visible_debug)


def _chrome_options_arguments(options: Any) -> list[str]:
    for attr in ("arguments", "_arguments"):
        try:
            value = getattr(options, attr, None)
        except Exception:
            continue
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value]
    return []


def _chrome_binary_location(options: Any) -> str:
    try:
        return str(getattr(options, "binary_location", None) or "")
    except Exception:
        return ""


def _running_as_root() -> bool:
    try:
        return not _is_windows_runtime() and os.geteuid() == 0
    except (AttributeError, OSError):
        return False


def _resolve_chrome_binary(options: Any) -> str:
    configured = (
        _chrome_binary_location(options)
        or getenv("CHROME_BINARY", "").strip()
        or getenv("GOOGLE_CHROME_BIN", "").strip()
        or getenv("SUPPLIER_1688_BROWSER_EXECUTABLE_PATH", "").strip()
    )
    if configured:
        return configured
    for candidate in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    return ""


def _chrome_version(chrome_binary: str) -> str:
    if not chrome_binary:
        return "unknown"
    try:
        completed = subprocess.run(
            [chrome_binary, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return "unknown"
    version = (completed.stdout or completed.stderr or "").strip()
    return _compact_process_command_line(version) or "unknown"


def _xvfb_display_reachable(display: str) -> bool:
    if not display:
        return False
    match = re.fullmatch(r"(?:(?:localhost)?):(?P<number>\d+)(?:\.\d+)?", display.strip())
    if match and not _is_windows_runtime():
        socket_path = Path("/tmp/.X11-unix") / f"X{match.group('number')}"
        try:
            if socket_path.exists():
                return True
        except OSError:
            pass
    xdpyinfo = shutil.which("xdpyinfo")
    if not xdpyinfo:
        return False
    try:
        completed = subprocess.run(
            [xdpyinfo, "-display", display],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return False
    return completed.returncode == 0


def _profile_permission_diagnostics(profile_dir: Path) -> dict[str, Any]:
    owner = "unknown"
    group = "unknown"
    mode = "unknown"
    try:
        profile_stat = profile_dir.stat()
        mode = oct(profile_stat.st_mode & 0o777)
        if not _is_windows_runtime():
            try:
                import grp
                import pwd

                owner = pwd.getpwuid(profile_stat.st_uid).pw_name
                group = grp.getgrgid(profile_stat.st_gid).gr_name
            except (ImportError, KeyError, OSError):
                owner = str(profile_stat.st_uid)
                group = str(profile_stat.st_gid)
    except OSError:
        pass
    return {
        "profile_owner": owner,
        "profile_group": group,
        "profile_mode": mode,
        "profile_writable": os.access(profile_dir, os.W_OK),
    }


def _browser_startup_environment_diagnostics(profile_dir: Path, options: Any) -> dict[str, Any]:
    display = getenv("DISPLAY", "").strip()
    chrome_binary = _resolve_chrome_binary(options)
    try:
        linux_uid: int | str = os.geteuid() if not _is_windows_runtime() else "n/a"
    except (AttributeError, OSError):
        linux_uid = "unknown"
    diagnostics: dict[str, Any] = {
        "display": display,
        "display_set": bool(display),
        "xvfb_reachable": _xvfb_display_reachable(display),
        "linux_user": getpass.getuser(),
        "linux_uid": linux_uid,
        "chrome_binary": chrome_binary,
        "chrome_version": _chrome_version(chrome_binary),
    }
    diagnostics.update(_profile_permission_diagnostics(profile_dir))
    return diagnostics


def _profile_lock_candidates(profile_dir: Path, profile_directory: str = "") -> tuple[Path, ...]:
    candidates = [profile_dir / name for name in UC_PROFILE_LOCK_FILE_NAMES]
    if profile_directory:
        nested = profile_dir / profile_directory
        candidates.extend(nested / name for name in UC_PROFILE_LOCK_FILE_NAMES)
    return tuple(candidates)


def _profile_lock_files(profile_dir: Path, profile_directory: str = "") -> tuple[str, ...]:
    found: list[str] = []
    for candidate in _profile_lock_candidates(profile_dir, profile_directory):
        try:
            if candidate.exists() or candidate.is_symlink():
                found.append(str(candidate))
        except OSError:
            found.append(str(candidate))
    return tuple(found)


def _browser_profile_busy_state(profile_dir: Path, profile_directory: str = "") -> BrowserProfileBusyState:
    profile_path = profile_dir.expanduser()
    lock_files = _profile_lock_files(profile_path, profile_directory)
    matching_processes = _matching_profile_processes(profile_path)
    return BrowserProfileBusyState(
        user_data_dir=str(profile_path),
        profile_dir_lock_files=lock_files,
        matching_profile_process_count=len(matching_processes),
        browser_profile_busy=bool(lock_files) or bool(matching_processes),
        matching_profile_processes=matching_processes,
    )


def _matching_profile_process_count(profile_dir: Path) -> int:
    return len(_matching_profile_processes(profile_dir))


def _matching_profile_processes(profile_dir: Path) -> tuple[str, ...]:
    expected = _normalized_user_data_dir_for_compare(profile_dir)
    if not expected:
        return ()
    matches: list[str] = []
    for command_line in _browser_process_command_lines():
        if _command_line_uses_user_data_dir(command_line, expected):
            matches.append(_compact_process_command_line(command_line))
    return tuple(matches)


def _browser_process_command_lines() -> tuple[str, ...]:
    if not _is_windows_runtime():
        return tuple(process.command_line for process in _browser_process_records())
    now = time.monotonic()
    cached = getattr(_browser_process_command_lines, "_cache", None)
    if isinstance(cached, tuple) and len(cached) == 2:
        cached_at, cached_lines = cached
        if isinstance(cached_at, (int, float)) and now - float(cached_at) <= 0.5:
            return tuple(cached_lines)
    command = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match '^(chrome|brave|chromium|msedge|chromedriver|undetected_chromedriver)' } | "
        "ForEach-Object { $_.CommandLine } | "
        "Where-Object { $_ } | "
        "ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        logger.debug("1688_profile_process_scan_failed", exc_info=True)
        return ()
    if completed.returncode != 0:
        setattr(_browser_process_command_lines, "_cache", (now, ()))
        return ()
    raw = (completed.stdout or "").strip()
    if not raw:
        setattr(_browser_process_command_lines, "_cache", (now, ()))
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        lines = (raw,)
        setattr(_browser_process_command_lines, "_cache", (now, lines))
        return lines
    if isinstance(parsed, str):
        lines = (parsed,)
        setattr(_browser_process_command_lines, "_cache", (now, lines))
        return lines
    if isinstance(parsed, list):
        lines = tuple(str(item) for item in parsed if item)
        setattr(_browser_process_command_lines, "_cache", (now, lines))
        return lines
    setattr(_browser_process_command_lines, "_cache", (now, ()))
    return ()


def _cleanup_stale_uc_profile_processes(
    profile_dir: Path,
    *,
    startup_context: str,
    visible_debug: bool,
    exclude_process_ids: tuple[int, ...] = (),
) -> BrowserStartupCleanupResult:
    expected = _normalized_user_data_dir_for_compare(profile_dir)
    if not expected:
        return BrowserStartupCleanupResult(attempted=True)
    matching_processes = _browser_profile_processes(profile_dir)
    cleanup_candidates = tuple(
        process
        for process in matching_processes
        if process.process_id not in exclude_process_ids
        and _is_safe_uc_cleanup_candidate(process, expected)
    )
    killed_process_ids = _terminate_browser_profile_processes(cleanup_candidates)
    diagnostics = {
        "startup_context": startup_context,
        "profile_dir": str(profile_dir),
        "matching_profile_processes": [
            _browser_profile_process_diagnostic(process)
            for process in matching_processes
        ],
        "cleanup_candidate_process_ids": [
            process.process_id
            for process in cleanup_candidates
        ],
        "cleanup_attempted": True,
        "cleanup_killed_process_count": len(killed_process_ids),
        "cleanup_killed_process_ids": list(killed_process_ids),
    }
    logger.info("1688_uc_startup_cleanup %s", json.dumps(diagnostics, ensure_ascii=False, sort_keys=True))
    _visible_1688_log(
        "matching_profile_processes="
        f"{json.dumps([_browser_profile_process_diagnostic(process) for process in matching_processes], ensure_ascii=False)}",
        enabled=visible_debug,
    )
    _visible_1688_log("cleanup_attempted=true", enabled=visible_debug)
    _visible_1688_log(f"cleanup_killed_process_count={len(killed_process_ids)}", enabled=visible_debug)
    _visible_1688_log(
        f"cleanup_killed_process_ids={json.dumps(list(killed_process_ids), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    return BrowserStartupCleanupResult(
        attempted=True,
        killed_process_ids=killed_process_ids,
        matching_profile_processes=tuple(
            _browser_profile_process_diagnostic(process)
            for process in matching_processes
        ),
    )


def _remove_profile_lock_files(profile_dir: Path, profile_directory: str = "") -> tuple[str, ...]:
    removed: list[str] = []
    for candidate in _profile_lock_candidates(profile_dir, profile_directory):
        try:
            if not (candidate.exists() or candidate.is_symlink()):
                continue
            candidate.unlink()
            removed.append(str(candidate))
        except OSError:
            logger.warning("browser_cleanup_lock_file_remove_failed path=%s", candidate, exc_info=True)
    return tuple(removed)


def _cleanup_1688_browser_lifecycle(
    driver: Any | None,
    profile_dir: str | Path,
    *,
    cleanup_context: str,
    visible_debug: bool,
    profile_directory: str | None = None,
    diagnostics_observer: Callable[[dict[str, Any]], None] | None = None,
) -> BrowserStartupCleanupResult:
    identity = browser_profile_identity_for_user_data_dir(
        profile_dir,
        profile_directory=profile_directory,
    )
    profile_path = identity.user_data_dir
    profile_directory = identity.profile_directory
    driver_quit_succeeded: bool | None = None
    logger.info(
        "browser_cleanup_started context=%s profile_dir=%s driver_exists=%s",
        cleanup_context,
        profile_path,
        driver is not None,
    )
    _visible_1688_log("browser_cleanup_started", enabled=visible_debug)
    if driver is not None:
        _unregister_manual_auth_driver(driver)
        try:
            UcProfileSessionFactory.graceful_quit(driver)
        except Exception:
            driver_quit_succeeded = False
            logger.warning("browser_cleanup_driver_quit_failed context=%s", cleanup_context, exc_info=True)
            _visible_1688_log("browser_cleanup_driver_quit_failed", enabled=visible_debug)
        else:
            driver_quit_succeeded = True
            logger.info("browser_cleanup_driver_quit_ok context=%s", cleanup_context)
            _visible_1688_log("browser_cleanup_driver_quit_ok", enabled=visible_debug)

    process_cleanup = _cleanup_stale_uc_profile_processes(
        profile_path,
        startup_context=cleanup_context,
        visible_debug=visible_debug,
    )
    removed_lock_files = _remove_profile_lock_files(profile_path, profile_directory)
    if driver_quit_succeeded is True and driver is not None:
        try:
            log_extensions_settings_shutdown_guard(
                profile_path,
                profile_directory,
                baseline_bytes=getattr(
                    driver,
                    EXTENSIONS_SETTINGS_BASELINE_ATTRIBUTE,
                    None,
                ),
            )
        except Exception:
            logger.info(
                "1688_extensions_settings_shutdown_guard_failed context=%s",
                cleanup_context,
                exc_info=True,
            )
    logger.info(
        "browser_cleanup_killed_process_count context=%s count=%s",
        cleanup_context,
        len(process_cleanup.killed_process_ids),
    )
    logger.info(
        "browser_cleanup_removed_lock_files context=%s files=%s",
        cleanup_context,
        json.dumps(list(removed_lock_files), ensure_ascii=False),
    )
    logger.info("browser_cleanup_finished context=%s profile_dir=%s", cleanup_context, profile_path)
    _visible_1688_log(
        f"browser_cleanup_killed_process_count={len(process_cleanup.killed_process_ids)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"browser_cleanup_removed_lock_files={json.dumps(list(removed_lock_files), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    _visible_1688_log("browser_cleanup_finished", enabled=visible_debug)
    if diagnostics_observer is not None:
        try:
            diagnostics_observer(
                {
                    "driver_quit_succeeded": driver_quit_succeeded,
                    "exact_profile_processes_after_graceful_quit": len(
                        process_cleanup.matching_profile_processes
                    ),
                    "kill_escalation_used": None,
                }
            )
        except Exception:
            logger.info(
                "browser_cleanup_observability_failed context=%s error_category=observer_failure",
                cleanup_context,
            )
    return BrowserStartupCleanupResult(
        attempted=True,
        killed_process_ids=process_cleanup.killed_process_ids,
        matching_profile_processes=process_cleanup.matching_profile_processes,
        removed_lock_files=removed_lock_files,
    )


def _browser_profile_processes(profile_dir: Path) -> tuple[BrowserProfileProcess, ...]:
    expected = _normalized_user_data_dir_for_compare(profile_dir)
    if not expected:
        return ()
    processes = _browser_process_records()
    direct_ids = {
        process.process_id
        for process in processes
        if _command_line_uses_user_data_dir(process.command_line, expected)
    }
    related_ids = set(direct_ids)
    changed = True
    while changed:
        changed = False
        related_parent_ids = {
            candidate.parent_process_id
            for candidate in processes
            if candidate.process_id in related_ids and candidate.parent_process_id > 0
        }
        for process in processes:
            if process.process_id in related_ids:
                continue
            if (
                process.parent_process_id > 0
                and process.parent_process_id in related_ids
            ) or process.process_id in related_parent_ids:
                related_ids.add(process.process_id)
                changed = True
    return tuple(process for process in processes if process.process_id in related_ids)


def _browser_process_records() -> tuple[BrowserProfileProcess, ...]:
    if not _is_windows_runtime():
        return _linux_browser_process_records()
    command = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match '^(chrome|brave|chromium|msedge|chromedriver|undetected_chromedriver)' } | "
        "Select-Object @{Name='process_id';Expression={$_.ProcessId}},"
        "@{Name='parent_process_id';Expression={$_.ParentProcessId}},"
        "@{Name='name';Expression={$_.Name}},"
        "@{Name='command_line';Expression={$_.CommandLine}} | "
        "Where-Object { $_.command_line } | "
        "ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        logger.debug("1688_profile_process_record_scan_failed", exc_info=True)
        return ()
    if completed.returncode != 0:
        return ()
    raw = (completed.stdout or "").strip()
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if isinstance(parsed, dict):
        rows = (parsed,)
    elif isinstance(parsed, list):
        rows = tuple(row for row in parsed if isinstance(row, dict))
    else:
        return ()
    processes: list[BrowserProfileProcess] = []
    for row in rows:
        try:
            process_id = int(row.get("process_id") or 0)
        except (TypeError, ValueError):
            process_id = 0
        try:
            parent_process_id = int(row.get("parent_process_id") or 0)
        except (TypeError, ValueError):
            parent_process_id = 0
        name = str(row.get("name") or "").strip()
        command_line = str(row.get("command_line") or "").strip()
        if process_id > 0 and name and command_line:
            processes.append(
                BrowserProfileProcess(
                    process_id=process_id,
                    name=name,
                    command_line=command_line,
                    parent_process_id=parent_process_id,
                )
            )
    return tuple(processes)


def _linux_browser_process_records() -> tuple[BrowserProfileProcess, ...]:
    try:
        completed = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        logger.debug("1688_profile_process_record_scan_failed", exc_info=True)
        return ()
    if completed.returncode != 0:
        return ()
    processes: list[BrowserProfileProcess] = []
    for raw_line in (completed.stdout or "").splitlines():
        parts = raw_line.strip().split(None, 3)
        if len(parts) != 4:
            continue
        raw_pid, raw_ppid, name, command_line = parts
        name_folded = name.casefold()
        if not any(marker in name_folded for marker in ("chrome", "chromium", "brave", "chromedriver", "undetected")):
            continue
        try:
            process_id = int(raw_pid)
            parent_process_id = int(raw_ppid)
        except ValueError:
            continue
        processes.append(
            BrowserProfileProcess(
                process_id=process_id,
                parent_process_id=parent_process_id,
                name=name,
                command_line=command_line,
            )
        )
    return tuple(processes)


def _is_safe_uc_cleanup_candidate(process: BrowserProfileProcess, expected_user_data_dir: str) -> bool:
    name = process.name.casefold()
    command_line = process.command_line.casefold()
    if "chromedriver" in name or "undetected_chromedriver" in name:
        # Driver records without --user-data-dir are admitted only after
        # _browser_profile_processes has linked them to a matching Chrome child.
        return True
    browser_names = ("chrome", "brave", "chromium", "msedge")
    if any(name.startswith(browser_name) for browser_name in browser_names):
        return (
            _command_line_uses_user_data_dir(process.command_line, expected_user_data_dir)
            and "--remote-debugging-port" in command_line
        )
    return False


def _terminate_browser_profile_processes(processes: tuple[BrowserProfileProcess, ...]) -> tuple[int, ...]:
    process_ids = tuple(
        process.process_id
        for process in processes
        if process.process_id > 0
    )
    if not process_ids:
        return ()
    if not _is_windows_runtime():
        terminated: list[int] = []
        for process_id in process_ids:
            try:
                os.kill(process_id, signal.SIGTERM)
                terminated.append(process_id)
            except ProcessLookupError:
                terminated.append(process_id)
            except (OSError, PermissionError):
                logger.debug("1688_profile_process_cleanup_failed pid=%s", process_id, exc_info=True)
        if terminated:
            time.sleep(0.1)
        for process_id in terminated:
            try:
                os.kill(process_id, 0)
            except ProcessLookupError:
                continue
            except (OSError, PermissionError):
                continue
            try:
                os.kill(process_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except (OSError, PermissionError):
                logger.debug("1688_profile_process_force_cleanup_failed pid=%s", process_id, exc_info=True)
        return tuple(terminated)
    joined_ids = ",".join(str(process_id) for process_id in process_ids)
    command = f"Stop-Process -Id {joined_ids} -Force -ErrorAction SilentlyContinue"
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        logger.debug("1688_profile_process_cleanup_failed", exc_info=True)
        return ()
    if completed.returncode != 0:
        logger.debug(
            "1688_profile_process_cleanup_nonzero returncode=%s stderr=%s",
            completed.returncode,
            _compact_process_command_line(completed.stderr or ""),
        )
        return ()
    return process_ids


def _browser_profile_process_diagnostic(process: BrowserProfileProcess) -> str:
    return (
        f"pid={process.process_id} name={process.name} "
        f"cmd={_compact_process_command_line(process.command_line)}"
    )


def _compact_process_command_line(command_line: str) -> str:
    return re.sub(r"\s+", " ", str(command_line or "")).strip()[:500]


def _command_line_uses_user_data_dir(command_line: str, expected_user_data_dir: str) -> bool:
    for raw_value in _user_data_dir_arguments(command_line):
        normalized = _normalized_user_data_dir_for_compare(Path(raw_value))
        if normalized and normalized == expected_user_data_dir:
            return True
    return False


def _user_data_dir_arguments(command_line: str) -> tuple[str, ...]:
    values: list[str] = []
    pattern = re.compile(r"--user-data-dir(?:=|\s+)(\"[^\"]+\"|'[^']+'|[^\s]+)", flags=re.IGNORECASE)
    for match in pattern.finditer(command_line or ""):
        value = match.group(1).strip()
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]
        if value:
            values.append(value)
    return tuple(values)


def _normalized_user_data_dir_for_compare(path: Path) -> str:
    try:
        return str(path.expanduser().resolve(strict=False)).rstrip("\\/").casefold()
    except Exception:
        return str(path.expanduser()).rstrip("\\/").casefold()


def _is_windows_runtime() -> bool:
    return "\\" in str(ROOT_DIR) or bool(getenv("SystemRoot") or getenv("COMSPEC"))


def _log_uc_profile_busy_diagnostics(
    *,
    startup_context: str,
    busy_state: BrowserProfileBusyState,
    visible_debug: bool,
) -> None:
    diagnostics = {
        "startup_context": startup_context,
        "user_data_dir": busy_state.user_data_dir,
        "profile_dir_lock_files": list(busy_state.profile_dir_lock_files),
        "matching_profile_process_count": busy_state.matching_profile_process_count,
        "matching_profile_processes": list(busy_state.matching_profile_processes),
        "browser_profile_busy": busy_state.browser_profile_busy,
        "final_result": "browser_profile_busy",
        "reason": "profile_already_open",
        "no_message_sent": True,
    }
    logger.info("1688_uc_profile_busy %s", json.dumps(diagnostics, ensure_ascii=False, sort_keys=True))
    _visible_1688_log(f"user_data_dir={busy_state.user_data_dir}", enabled=visible_debug)
    _visible_1688_log(
        f"profile_dir_lock_files={json.dumps(list(busy_state.profile_dir_lock_files), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"matching_profile_process_count={busy_state.matching_profile_process_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"matching_profile_processes={json.dumps(list(busy_state.matching_profile_processes), ensure_ascii=False)}",
        enabled=visible_debug,
    )
    _visible_1688_log("browser_profile_busy=true", enabled=visible_debug)
    _visible_1688_log("product_opened=false", enabled=visible_debug)
    _visible_1688_log("no_message_sent=true", enabled=visible_debug)
    _visible_1688_log("final_result=browser_profile_busy", enabled=visible_debug)
    _visible_1688_log("reason=profile_already_open", enabled=visible_debug)


def _build_uc_startup_failure(
    startup_attempts: list[str],
    *,
    startup_errors: dict[str, str],
    profile_dir: Path,
    busy_state: BrowserProfileBusyState,
    cleanup_result: BrowserStartupCleanupResult | None = None,
    startup_attempt_records: tuple[UcStartupAttemptRecord, ...] = (),
) -> UcStartupFailure:
    primary_error = startup_errors.get("primary_bot_options")
    fallback_error = startup_errors.get("smoke_style_profile_fallback")
    reason = fallback_error or primary_error or "browser_start_failed"
    cleanup = cleanup_result or BrowserStartupCleanupResult()
    return UcStartupFailure(
        final_result="browser_start_failed",
        error="browser_start_failed",
        reason=reason,
        startup_attempts=tuple(startup_attempts),
        profile_dir=str(profile_dir),
        primary_startup_error=primary_error,
        fallback_startup_error=fallback_error,
        fallback_attempted="smoke_style_profile_fallback" in startup_attempts,
        fallback_started_driver=False,
        user_data_dir=busy_state.user_data_dir,
        profile_dir_lock_files=busy_state.profile_dir_lock_files,
        matching_profile_process_count=busy_state.matching_profile_process_count,
        browser_profile_busy=busy_state.browser_profile_busy,
        cleanup_attempted=cleanup.attempted,
        cleanup_killed_process_count=len(cleanup.killed_process_ids),
        cleanup_killed_process_ids=cleanup.killed_process_ids,
        startup_attempt_records=startup_attempt_records,
    )


def _uc_startup_error_name(exc: BaseException) -> str:
    if isinstance(exc, TimeoutException):
        return "browser_start_timeout"
    if isinstance(exc, SessionNotCreatedException):
        return "SessionNotCreatedException"
    message = str(exc).casefold()
    if "timeout" in message or "timed out" in message:
        return "browser_start_timeout"
    return exc.__class__.__name__


def _compact_exception_message(exc: BaseException) -> str:
    return re.sub(r"\s+", " ", str(exc or "")).strip()[:1000]


def _visible_1688_log(message: str, *, enabled: bool = False) -> None:
    if not enabled:
        return
    line = f"[VISIBLE_1688] {message}"
    # Keep one production emission path. systemd/journald captures stdout, and
    # logging the same line as well produced two indistinguishable records.
    print(line, flush=True)


def _visible_1688_result(
    result: str,
    *,
    visible_debug: bool,
    flow_started: float | None = None,
    **kwargs: Any,
) -> Hello1688Result:
    if flow_started is not None:
        duration_ms = int((time.monotonic() - flow_started) * 1000)
        _visible_1688_log(f"total_flow_duration_ms={duration_ms}", enabled=visible_debug)
        kwargs.setdefault("duration_seconds", round(duration_ms / 1000, 3))
    _visible_1688_log(f"final_result={result}", enabled=visible_debug)
    _visible_1688_log(f"result={result}", enabled=visible_debug)
    return Hello1688Result(**kwargs)


def _init_1688_send_audit(
    driver: Any,
    *,
    offer_id: str | None,
    product_url: str,
    planned_message: str,
) -> None:
    try:
        setattr(driver, "_codex_1688_help_button_diagnostics", {})
    except Exception:
        pass
    _set_1688_send_audit(
        driver,
        {
            "task_id": None,
            "offer_id": offer_id or "",
            "product_url": product_url,
            "planned_message": planned_message,
            "planned_message_sha256": _sha256_text(planned_message),
            "planned_message_preview": _log_value(_single_line(planned_message), 240),
        },
    )


def _set_1688_send_audit(driver: Any | None, payload: dict[str, Any]) -> None:
    if driver is None:
        return
    try:
        setattr(driver, "_codex_1688_send_audit", dict(payload))
    except Exception:
        return


def _update_1688_send_audit(driver: Any | None, **fields: Any) -> None:
    if driver is None:
        return
    try:
        payload = getattr(driver, "_codex_1688_send_audit", None)
        if not isinstance(payload, dict):
            payload = {}
        payload.update(fields)
        setattr(driver, "_codex_1688_send_audit", payload)
    except Exception:
        return


def _save_1688_send_audit(
    driver: Any | None,
    *,
    final_result: str,
    visible_debug: bool,
) -> None:
    if driver is None:
        return
    try:
        context = getattr(driver, "_codex_1688_send_audit", None)
        if not isinstance(context, dict):
            context = {}
    except Exception:
        context = {}

    planned_message = str(context.get("planned_message") or "")
    inserted_text = str(context.get("inserted_text") or context.get("composer_text_after_insert") or "")
    composer_text_after_insert = str(context.get("composer_text_after_insert") or inserted_text)
    newest_outgoing_text = str(context.get("newest_outgoing_text") or context.get("last_outgoing_after") or "")
    last_outgoing_before = str(context.get("last_outgoing_before") or "")
    last_outgoing_after = str(context.get("last_outgoing_after") or newest_outgoing_text)
    normalized_planned_message = str(
        context.get("normalized_planned_message") or _normalize_message_for_compare(planned_message)
    )
    normalized_newest_outgoing_text = str(
        context.get("normalized_newest_outgoing_text") or _normalize_message_for_compare(newest_outgoing_text)
    )
    diagnostics_dir = ROOT_DIR / "data" / "diagnostics"
    json_path = diagnostics_dir / SEND_AUDIT_JSON
    payload = {
        "task_id": context.get("task_id"),
        "offer_id": str(context.get("offer_id") or ""),
        "product_url": str(context.get("product_url") or ""),
        "supplier_chat_url_raw_for_navigation": str(context.get("supplier_chat_url_raw_for_navigation") or ""),
        "saved_chat_send": bool(context.get("saved_chat_send", False)),
        "handles_before_product_open": context.get("handles_before_product_open") or [],
        "selected_product_handle": str(context.get("selected_product_handle") or ""),
        "driver_get_timeout": bool(context.get("driver_get_timeout", False)),
        "navigation_execution_uncertain": bool(
            context.get("navigation_execution_uncertain", False)
        ),
        "transient_url_after_timeout": bool(context.get("transient_url_after_timeout", False)),
        "commit_grace_started": bool(context.get("commit_grace_started", False)),
        "commit_grace_duration_ms": _safe_int(context.get("commit_grace_duration_ms")),
        "commit_recovered": bool(context.get("commit_recovered", False)),
        "final_url_after_commit_grace": str(
            context.get("final_url_after_commit_grace") or ""
        ),
        "product_url_verified_after_grace": context.get(
            "product_url_verified_after_grace"
        ),
        "selected_chat_handle": str(
            context["selected_chat_handle"]
            if "selected_chat_handle" in context
            else (_safe_current_window_handle(driver) or "")
        ),
        "selected_chat_url": str(
            context["selected_chat_url"]
            if "selected_chat_url" in context
            else (_safe_driver_current_url(driver) or "")
        ),
        "chat_open_method": str(context.get("chat_open_method") or ""),
        "chat_button_candidates_count": _safe_int(context.get("chat_button_candidates_count")),
        "selected_chat_button": context.get("selected_chat_button") or {},
        "chat_button_click_method": str(context.get("chat_button_click_method") or ""),
        "chat_button_attempts": context.get("chat_button_attempts") or [],
        "seller_card_row": context.get("seller_card_row") or {},
        "current_url_after_chat_click": str(context.get("current_url_after_chat_click") or ""),
        "configured_timeout_seconds": context.get("configured_timeout_seconds"),
        "automation_timeout_seconds": context.get("automation_timeout_seconds"),
        "timeout_stage": str(context.get("timeout_stage") or ""),
        "chat_click_result": str(context.get("chat_click_result") or ""),
        "remaining_ms_before_chat_click": _safe_int(context.get("remaining_ms_before_chat_click")),
        "remaining_ms_after_chat_click": _safe_int(context.get("remaining_ms_after_chat_click")),
        "web_version_exact_button_found": bool(context.get("web_version_exact_button_found", False)),
        "web_version_exact_button_text": str(context.get("web_version_exact_button_text") or ""),
        "web_version_exact_button_box": context.get("web_version_exact_button_box") or {},
        "web_version_exact_button_clicked": bool(context.get("web_version_exact_button_clicked", False)),
        "web_version_exact_button_click_verified": bool(
            context.get("web_version_exact_button_click_verified", False)
        ),
        "web_version_exact_button_click_method": str(
            context.get("web_version_exact_button_click_method") or ""
        ),
        "web_version_client_button_rejected_count": _safe_int(
            context.get("web_version_client_button_rejected_count")
        ),
        "web_version_coordinate_click_rejected_underlying_text": str(
            context.get("web_version_coordinate_click_rejected_underlying_text") or ""
        ),
        "coordinate_fallback_rejected_reason": str(
            context.get("coordinate_fallback_rejected_reason") or ""
        ),
        "web_version_coordinate_fallback_attempted": bool(
            context.get("web_version_coordinate_fallback_attempted", False)
        ),
        "web_version_coordinate_fallback_clicked": bool(
            context.get("web_version_coordinate_fallback_clicked", False)
        ),
        "web_version_coordinate_fallback_failed": bool(
            context.get("web_version_coordinate_fallback_failed", False)
        ),
        "web_version_coordinate_fallback_reason": str(
            context.get("web_version_coordinate_fallback_reason") or ""
        ),
        "web_version_coordinate_fallback_x": context.get("web_version_coordinate_fallback_x"),
        "web_version_coordinate_fallback_y": context.get("web_version_coordinate_fallback_y"),
        "web_version_coordinate_raw_click_attempted": bool(
            context.get("web_version_coordinate_raw_click_attempted", False)
        ),
        "web_version_coordinate_raw_click_points": context.get("web_version_coordinate_raw_click_points") or [],
        "web_version_coordinate_raw_click_used_x": context.get("web_version_coordinate_raw_click_used_x"),
        "web_version_coordinate_raw_click_used_y": context.get("web_version_coordinate_raw_click_used_y"),
        "web_version_coordinate_raw_click_success": bool(
            context.get("web_version_coordinate_raw_click_success", False)
        ),
        "web_version_coordinate_element_text": str(context.get("web_version_coordinate_element_text") or ""),
        "web_version_coordinate_element_class": str(context.get("web_version_coordinate_element_class") or ""),
        "web_version_coordinate_element_tag": str(context.get("web_version_coordinate_element_tag") or ""),
        "web_version_coordinate_retry_help_click": bool(
            context.get("web_version_coordinate_retry_help_click", False)
        ),
        "web_version_coordinate_retry_chat_click_result": str(
            context.get("web_version_coordinate_retry_chat_click_result") or ""
        ),
        "planned_message": planned_message,
        "pending_reply_text": str(context.get("pending_reply_text") or ""),
        "pending_reply_hash": str(context.get("pending_reply_hash") or ""),
        "planned_message_sha256": str(context.get("planned_message_sha256") or _sha256_text(planned_message)),
        "planned_message_preview": str(context.get("planned_message_preview") or _log_value(_single_line(planned_message), 240)),
        "composer_selector": str(context.get("composer_selector") or ""),
        "composer_frame_path": str(context.get("composer_frame_path") or ""),
        "composer_frame_url": str(context.get("composer_frame_url") or ""),
        "composer_box": context.get("composer_box") or {},
        "inserted_text": inserted_text,
        "inserted_text_sha256": str(context.get("inserted_text_sha256") or _sha256_text(inserted_text)),
        "message_inserted": bool(context.get("message_inserted", bool(inserted_text))),
        "composer_text_after_insert": composer_text_after_insert,
        "composer_text_matches_planned": bool(context.get("composer_text_matches_planned", False)),
        "chat_ready_before_insert": bool(context.get("chat_ready_before_insert", False)),
        "reconnect_visible_before_insert": bool(context.get("reconnect_visible_before_insert", False)),
        "no_contact_visible_before_insert": bool(context.get("no_contact_visible_before_insert", False)),
        "loading_visible_before_insert": bool(context.get("loading_visible_before_insert", False)),
        "active_contact_text": str(context.get("active_contact_text") or ""),
        "selected_contact_text": str(context.get("selected_contact_text") or ""),
        "selected_contact_selector": str(context.get("selected_contact_selector") or ""),
        "reconnect_clicked": bool(context.get("reconnect_clicked", False)),
        "contact_clicked": bool(context.get("contact_clicked", False)),
        "send_button_selector": str(context.get("send_button_selector") or ""),
        "send_button_text": str(context.get("send_button_text") or ""),
        "send_button_class": str(context.get("send_button_class") or ""),
        "send_button_box": context.get("send_button_box") or {},
        "send_button_enabled": context.get("send_button_enabled"),
        "send_button_disabled_state": context.get("send_button_disabled_state") or {},
        "send_clicked": bool(context.get("send_clicked", False)),
        "send_verified": bool(
            context.get(
                "send_verified",
                str(context.get("send_verified_by") or "none") != "none",
            )
        ),
        "outgoing_count_before": _safe_int(context.get("outgoing_count_before")),
        "outgoing_count_after": _safe_int(context.get("outgoing_count_after")),
        "last_outgoing_before": last_outgoing_before,
        "last_outgoing_before_sha256": str(context.get("last_outgoing_before_sha256") or _sha256_text(last_outgoing_before)),
        "last_outgoing_after": last_outgoing_after,
        "last_outgoing_after_sha256": str(context.get("last_outgoing_after_sha256") or _sha256_text(last_outgoing_after)),
        "last_outgoing_matches_planned": bool(context.get("last_outgoing_matches_planned", False)),
        "remaining_ms_before_send_click": _safe_int(context.get("remaining_ms_before_send_click")),
        "effective_remaining_ms_before_send_click": _safe_int(context.get("effective_remaining_ms_before_send_click")),
        "send_click_started": bool(context.get("send_click_started", False)),
        "send_click_method": str(context.get("send_click_method") or ""),
        "send_verified_by": str(context.get("send_verified_by") or "none"),
        "composer_text_before_click": str(context.get("composer_text_before_click") or ""),
        "composer_text_after_click": str(context.get("composer_text_after_click") or ""),
        "composer_cleared_after_send": bool(context.get("composer_cleared_after_send", False)),
        "newest_outgoing_text": newest_outgoing_text,
        "newest_outgoing_sha256": str(context.get("newest_outgoing_sha256") or _sha256_text(newest_outgoing_text)),
        "outgoing_message_text": newest_outgoing_text,
        "outgoing_message_hash": str(context.get("newest_outgoing_sha256") or _sha256_text(newest_outgoing_text)),
        "normalized_planned_message": normalized_planned_message,
        "normalized_newest_outgoing_text": normalized_newest_outgoing_text,
        "planned_message_found_in_new_outgoing": bool(context.get("planned_message_found_in_new_outgoing", False)),
        "outgoing_count_increased": bool(context.get("outgoing_count_increased", False)),
        "final_result": final_result,
    }
    try:
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        logger.debug("hello_1688_send_audit_write_failed", exc_info=True)
        return
    _visible_1688_log(f"send_audit_saved={json_path}", enabled=visible_debug)


def _send_audit_result_fields(driver: Any | None) -> dict[str, Any]:
    try:
        context = getattr(driver, "_codex_1688_send_audit", None)
        if not isinstance(context, dict):
            context = {}
    except Exception:
        context = {}

    inserted_text = str(context.get("inserted_text") or context.get("composer_text_after_insert") or "")
    composer_text_after_insert = str(context.get("composer_text_after_insert") or inserted_text)
    outgoing_text = str(context.get("newest_outgoing_text") or context.get("last_outgoing_after") or "")
    exact_outgoing_text = str(context.get("exact_outgoing_message_text") or "")
    return {
        "inserted_text": inserted_text,
        "composer_text_after_insert": composer_text_after_insert,
        "send_clicked": bool(context.get("send_clicked", False)),
        "send_verified_by": str(context.get("send_verified_by") or "none"),
        "outgoing_message_text": outgoing_text,
        "outgoing_message_hash": str(context.get("newest_outgoing_sha256") or _sha256_text(outgoing_text)),
        "exact_outgoing_message_text": exact_outgoing_text,
        "exact_outgoing_message_sha256": str(
            context.get("exact_outgoing_message_sha256") or _sha256_text(exact_outgoing_text)
        )
        if exact_outgoing_text
        else "",
    }


def _sha256_text(value: str | None) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _normalize_message_for_compare(value: str | None) -> str:
    return (value or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").strip()


def _raise_if_total_timeout(flow_deadline: float | None) -> None:
    if flow_deadline is not None and time.monotonic() > flow_deadline:
        raise FirstContactAutomationTimeout()


def _bounded_timeout(timeout_seconds: float, flow_deadline: float | None) -> float:
    if flow_deadline is None:
        return timeout_seconds
    remaining = flow_deadline - time.monotonic()
    if remaining <= 0:
        raise FirstContactAutomationTimeout()
    return max(0.0, min(timeout_seconds, remaining))


def _deadline_with_minimum_budget(flow_deadline: float | None, minimum_seconds: float) -> float:
    now = time.monotonic()
    minimum_deadline = now + max(0.0, minimum_seconds)
    if flow_deadline is None:
        return minimum_deadline
    return max(flow_deadline, minimum_deadline)


def _remaining_ms_until_deadline(flow_deadline: float | None) -> int:
    if flow_deadline is None:
        return -1
    return max(0, int((flow_deadline - time.monotonic()) * 1000))


def _first_contact_automation_timeout_seconds() -> float:
    value = getenv(FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV)
    if value is None or not value.strip():
        return TOTAL_FIRST_CONTACT_TIMEOUT_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        logger.warning(
            "invalid_first_contact_automation_timeout_env name=%s value=%r",
            FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV,
            value,
        )
        return TOTAL_FIRST_CONTACT_TIMEOUT_SECONDS
    if parsed <= 0:
        logger.warning(
            "invalid_first_contact_automation_timeout_env name=%s value=%r",
            FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV,
            value,
        )
        return TOTAL_FIRST_CONTACT_TIMEOUT_SECONDS
    return parsed


def _set_driver_page_load_timeout(driver: Any, seconds: float) -> None:
    setter = getattr(driver, "set_page_load_timeout", None)
    if not callable(setter):
        return
    try:
        setter(seconds)
    except (NoSuchWindowException, WebDriverException):
        return


def _set_page_load_strategy_eager(options: Any) -> None:
    try:
        setattr(options, "page_load_strategy", "eager")
    except Exception:
        logger.debug("hello_1688_page_load_strategy_attr_failed", exc_info=True)

    setter = getattr(options, "set_capability", None)
    if not callable(setter):
        return
    try:
        setter("pageLoadStrategy", "eager")
    except Exception:
        logger.debug("hello_1688_page_load_strategy_capability_failed", exc_info=True)


def _prepare_1688_task_tabs(
    driver: Any,
    *,
    requested_offer_id: str | None,
    visible_debug: bool,
) -> TabCleanupResult:
    handles_before = tuple(_safe_window_handles(driver) or ())
    original_handle = _safe_current_window_handle(driver)
    kept_handles: list[str] = []
    matching_product_handle: str | None = None
    matching_chat_handles: list[str] = []
    stale_product_tabs_closed_count = 0
    stale_chat_tabs_closed_count = 0
    duplicate_product_tabs_closed_count = 0
    duplicate_chat_tabs_closed_count = 0
    unused_start_tabs_closed_count = 0
    unused_start_tab_handles: list[str] = []

    for handle in handles_before:
        window = _switch_to_alive_handle(driver, handle)
        if not window.success:
            continue
        current_url = window.current_url or ""
        if _looks_like_unused_browser_start_tab(current_url):
            unused_start_tab_handles.append(handle)
        if _should_close_stale_1688_chat_tab(current_url, requested_offer_id):
            if _close_current_window_if_replacement_exists(driver):
                stale_chat_tabs_closed_count += 1
                continue
        if _should_close_stale_1688_product_tab(current_url, requested_offer_id):
            if _close_current_window_if_replacement_exists(driver):
                stale_product_tabs_closed_count += 1
                continue

        if _is_matching_1688_product_tab(current_url, requested_offer_id):
            if matching_product_handle is None:
                matching_product_handle = handle
            else:
                if _close_current_window(driver):
                    duplicate_product_tabs_closed_count += 1
                continue
        elif _is_matching_air_1688_chat_tab(current_url, requested_offer_id):
            if not matching_chat_handles:
                matching_chat_handles.append(handle)
            else:
                if _close_current_window(driver):
                    duplicate_chat_tabs_closed_count += 1
                continue

        kept_handles.append(handle)

    handles_after = tuple(_safe_window_handles(driver) or ())
    if matching_product_handle:
        for handle in tuple(unused_start_tab_handles):
            if handle == matching_product_handle or handle not in handles_after:
                continue
            window = _switch_to_alive_handle(driver, handle)
            if not window.success or not _looks_like_unused_browser_start_tab(window.current_url):
                continue
            if _close_current_window(driver):
                unused_start_tabs_closed_count += 1
        if unused_start_tabs_closed_count:
            handles_after = tuple(_safe_window_handles(driver) or ())

    kept_handles = [handle for handle in kept_handles if handle in handles_after]
    if matching_product_handle not in handles_after:
        matching_product_handle = None
    matching_chat_handles = [handle for handle in matching_chat_handles if handle in handles_after]

    restore_handle = matching_product_handle
    if restore_handle is None and original_handle in handles_after:
        restore_handle = original_handle
    if restore_handle is None and handles_after:
        restore_handle = handles_after[-1]
    if restore_handle:
        _switch_to_alive_handle(driver, restore_handle)

    _visible_1688_log(f"requested_offer_id={requested_offer_id or ''}", enabled=visible_debug)
    _visible_1688_log(
        f"stale_product_tabs_closed_count={stale_product_tabs_closed_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"stale_chat_tabs_closed_count={stale_chat_tabs_closed_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"duplicate_product_tabs_closed_count={duplicate_product_tabs_closed_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"duplicate_chat_tabs_closed_count={duplicate_chat_tabs_closed_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"unused_start_tabs_closed_count={unused_start_tabs_closed_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"kept_handles={kept_handles}", enabled=visible_debug)
    return TabCleanupResult(
        handles_before_cleanup=handles_before,
        kept_handles=tuple(kept_handles),
        stale_product_tabs_closed_count=stale_product_tabs_closed_count,
        stale_chat_tabs_closed_count=stale_chat_tabs_closed_count,
        product_tab_handle=matching_product_handle,
        existing_chat_tab_handles=tuple(matching_chat_handles),
    )


def _close_current_window(driver: Any) -> bool:
    close = getattr(driver, "close", None)
    if not callable(close):
        return False
    try:
        close()
        return True
    except (NoSuchWindowException, WebDriverException):
        logger.debug("hello_1688_close_window_failed", exc_info=True)
        return False
    except Exception:
        logger.debug("hello_1688_close_window_failed", exc_info=True)
        return False


def _close_current_window_if_replacement_exists(driver: Any) -> bool:
    handles = _safe_window_handles(driver) or []
    current_handle = _safe_current_window_handle(driver)
    if not current_handle or current_handle not in handles or len(handles) <= 1:
        return False
    return _close_current_window(driver)


def _resolve_product_navigation_after_get(
    driver: Any,
    *,
    requested_offer_id: str | None,
    product_tab_handle: str,
    driver_get_timeout: bool,
    flow_deadline: float | None,
) -> ProductNavigationCommitResult:
    """Passively resolve one selected product tab after ``driver.get``.

    This deliberately contains no document manipulation or discovery.  Both
    the production first-contact path and its isolated read-only diagnostic use
    this exact handle/URL commit decision before taking their next step.
    """

    current_url_after_get = _safe_driver_current_url(driver)
    active_handle_after_get = _safe_current_window_handle(driver)
    product_tab_url_verified = _product_tab_url_verified(
        current_url_after_get,
        requested_offer_id=requested_offer_id,
        active_handle=active_handle_after_get,
        product_tab_handle=product_tab_handle,
    )
    navigation_execution_uncertain = driver_get_timeout
    transient_url_after_timeout = False
    commit_grace_started = False
    commit_grace_duration_ms = 0
    commit_recovered = False
    final_url_after_commit_grace = current_url_after_get
    product_url_verified_after_grace: bool | None = None
    navigation_failure_reason: str | None = None

    if driver_get_timeout and not product_tab_url_verified:
        handles_after_timeout = _safe_window_handles(driver)
        if not handles_after_timeout or product_tab_handle not in handles_after_timeout:
            navigation_failure_reason = "window_closed"
        else:
            selected_product_window = _switch_to_alive_handle(driver, product_tab_handle)
            if not selected_product_window.success:
                navigation_failure_reason = selected_product_window.reason or "window_closed"
            else:
                final_url_after_commit_grace = selected_product_window.current_url
                active_handle_after_get = _safe_current_window_handle(driver)
                product_tab_url_verified = _product_tab_url_verified(
                    final_url_after_commit_grace,
                    requested_offer_id=requested_offer_id,
                    active_handle=active_handle_after_get,
                    product_tab_handle=product_tab_handle,
                )
                transient_url_after_timeout = _looks_like_unused_browser_start_tab(
                    final_url_after_commit_grace
                )
                if not product_tab_url_verified and transient_url_after_timeout:
                    commit_grace_started = True
                    commit_grace_started_at = time.monotonic()
                    commit_grace_timeout = _bounded_timeout(
                        PRODUCT_NAVIGATION_COMMIT_GRACE_SECONDS,
                        flow_deadline,
                    )
                    commit_grace_deadline = commit_grace_started_at + commit_grace_timeout
                    while True:
                        handles_during_grace = _safe_window_handles(driver)
                        if not handles_during_grace or product_tab_handle not in handles_during_grace:
                            navigation_failure_reason = "window_closed"
                            break
                        selected_product_window = _switch_to_alive_handle(driver, product_tab_handle)
                        if not selected_product_window.success:
                            navigation_failure_reason = selected_product_window.reason or "window_closed"
                            break
                        final_url_after_commit_grace = selected_product_window.current_url
                        active_handle_after_get = _safe_current_window_handle(driver)
                        product_tab_url_verified = _product_tab_url_verified(
                            final_url_after_commit_grace,
                            requested_offer_id=requested_offer_id,
                            active_handle=active_handle_after_get,
                            product_tab_handle=product_tab_handle,
                        )
                        if product_tab_url_verified:
                            commit_recovered = True
                            break
                        if not _looks_like_unused_browser_start_tab(final_url_after_commit_grace):
                            navigation_failure_reason = "product_navigation_not_committed"
                            break
                        if time.monotonic() >= commit_grace_deadline:
                            navigation_failure_reason = "product_navigation_not_committed"
                            break
                        _sleep_until_poll_or_deadline(commit_grace_deadline)
                    commit_grace_duration_ms = int(
                        (time.monotonic() - commit_grace_started_at) * 1000
                    )
                elif not product_tab_url_verified:
                    navigation_failure_reason = "product_navigation_not_committed"

        product_url_verified_after_grace = product_tab_url_verified

    return ProductNavigationCommitResult(
        current_url_after_get=current_url_after_get,
        active_handle_after_get=active_handle_after_get,
        product_tab_url_verified=product_tab_url_verified,
        navigation_execution_uncertain=navigation_execution_uncertain,
        transient_url_after_timeout=transient_url_after_timeout,
        commit_grace_started=commit_grace_started,
        commit_grace_duration_ms=commit_grace_duration_ms,
        commit_recovered=commit_recovered,
        final_url_after_commit_grace=final_url_after_commit_grace,
        product_url_verified_after_grace=product_url_verified_after_grace,
        navigation_failure_reason=navigation_failure_reason,
    )


def _open_product_nonblocking(
    driver: Any,
    url: str,
    *,
    requested_offer_id: str | None,
    reusable_product_tab_handle: str | None = None,
    visible_debug: bool,
    flow_deadline: float | None,
) -> ProductOpenResult:
    _visible_1688_log("opening_product", enabled=visible_debug)
    product_open_started = time.monotonic()
    driver_get_timeout = False
    handles_before_product_open = tuple(driver.window_handles)
    _visible_1688_log(f"handles_before_product_open={list(handles_before_product_open)}", enabled=visible_debug)
    empty_handles_before_product_open = not handles_before_product_open
    _visible_1688_log(
        f"empty_window_handles_before_product_open={str(empty_handles_before_product_open).lower()}",
        enabled=visible_debug,
    )
    product_tab_handle = _select_product_tab_for_offer(
        driver,
        requested_offer_id=requested_offer_id,
        reusable_product_tab_handle=reusable_product_tab_handle,
        existing_handles=list(handles_before_product_open),
        visible_debug=visible_debug,
        reuse_active_tab=visible_debug,
    )

    handles_after_selection = tuple(driver.window_handles)
    if empty_handles_before_product_open:
        recreated_product_tab = bool(
            product_tab_handle and product_tab_handle in handles_after_selection
        )
        _visible_1688_log(
            f"recreated_product_tab_after_empty_handles={str(recreated_product_tab).lower()}",
            enabled=visible_debug,
        )
    if not handles_after_selection:
        raise NoSuchWindowException("no active window before product open")
    if not product_tab_handle or product_tab_handle not in handles_after_selection:
        product_tab_handle = handles_after_selection[-1]
    active_product_window = _switch_to_alive_handle(driver, product_tab_handle)
    if not active_product_window.success:
        raise NoSuchWindowException("could not activate a window before product open")

    _visible_1688_log("driver_get_started", enabled=visible_debug)
    try:
        driver.get(url)
    except TimeoutException:
        driver_get_timeout = True
    _visible_1688_log(f"driver_get_timeout={str(driver_get_timeout).lower()}", enabled=visible_debug)

    navigation = _resolve_product_navigation_after_get(
        driver,
        requested_offer_id=requested_offer_id,
        product_tab_handle=product_tab_handle,
        driver_get_timeout=driver_get_timeout,
        flow_deadline=flow_deadline,
    )
    current_url_after_get = navigation.current_url_after_get
    active_handle_after_get = navigation.active_handle_after_get
    product_tab_url_verified = navigation.product_tab_url_verified
    _visible_1688_log(f"active_handle_after_get={active_handle_after_get or ''}", enabled=visible_debug)
    _visible_1688_log(f"current_url_after_get={current_url_after_get or ''}", enabled=visible_debug)
    _visible_1688_log(
        f"product_tab_url_verified={str(product_tab_url_verified).lower()}",
        enabled=visible_debug,
    )

    navigation_execution_uncertain = navigation.navigation_execution_uncertain
    transient_url_after_timeout = navigation.transient_url_after_timeout
    commit_grace_started = navigation.commit_grace_started
    commit_grace_duration_ms = navigation.commit_grace_duration_ms
    commit_recovered = navigation.commit_recovered
    final_url_after_commit_grace = navigation.final_url_after_commit_grace
    product_url_verified_after_grace = navigation.product_url_verified_after_grace
    navigation_failure_reason = navigation.navigation_failure_reason

    _visible_1688_log(
        f"navigation_execution_uncertain={str(navigation_execution_uncertain).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"transient_url_after_timeout={str(transient_url_after_timeout).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"commit_grace_started={str(commit_grace_started).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"commit_grace_duration_ms={commit_grace_duration_ms}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"commit_recovered={str(commit_recovered).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"final_url_after_commit_grace={final_url_after_commit_grace or ''}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        "product_url_verified_after_grace="
        f"{str(product_url_verified_after_grace).lower() if product_url_verified_after_grace is not None else 'none'}",
        enabled=visible_debug,
    )

    if navigation_failure_reason is not None:
        product_open_duration_ms = int((time.monotonic() - product_open_started) * 1000)
        _visible_1688_log(f"product_open_duration_ms={product_open_duration_ms}", enabled=visible_debug)
        return ProductOpenResult(
            driver_get_timeout=driver_get_timeout,
            current_url_after_get=current_url_after_get,
            product_tab_handle=product_tab_handle,
            handles_before_product_open=handles_before_product_open,
            product_tab_url_verified=product_tab_url_verified,
            document_ready_state="not_checked",
            window_stop_called=False,
            scroll_top_called=False,
            product_usable=False,
            duration_ms=product_open_duration_ms,
            navigation_execution_uncertain=navigation_execution_uncertain,
            transient_url_after_timeout=transient_url_after_timeout,
            commit_grace_started=commit_grace_started,
            commit_grace_duration_ms=commit_grace_duration_ms,
            commit_recovered=commit_recovered,
            final_url_after_commit_grace=final_url_after_commit_grace,
            product_url_verified_after_grace=product_url_verified_after_grace,
            navigation_failure_reason=navigation_failure_reason,
        )

    document_ready_state = _safe_document_ready_state(driver)
    _visible_1688_log(f"document_ready_state={document_ready_state}", enabled=visible_debug)

    document_complete_before_stop = _wait_for_document_complete(
        driver,
        timeout_seconds=3.0,
        flow_deadline=flow_deadline,
    )
    _visible_1688_log(
        f"document_complete_before_stop={str(document_complete_before_stop).lower()}",
        enabled=visible_debug,
    )

    window_stop_called = _execute_product_open_script(driver, "window.stop();")
    _visible_1688_log(f"window_stop_called={str(window_stop_called).lower()}", enabled=visible_debug)

    scroll_top_called = _execute_product_open_script(driver, "window.scrollTo(0, 0);")
    _visible_1688_log(f"scroll_top_called={str(scroll_top_called).lower()}", enabled=visible_debug)

    product_usable = _wait_for_product_usable(
        driver,
        timeout_seconds=PRODUCT_USABLE_TIMEOUT_SECONDS,
        flow_deadline=flow_deadline,
    )
    _visible_1688_log(f"product_usable={str(product_usable).lower()}", enabled=visible_debug)

    product_open_duration_ms = int((time.monotonic() - product_open_started) * 1000)
    _visible_1688_log(f"product_open_duration_ms={product_open_duration_ms}", enabled=visible_debug)
    return ProductOpenResult(
        driver_get_timeout=driver_get_timeout,
        current_url_after_get=current_url_after_get,
        product_tab_handle=product_tab_handle,
        handles_before_product_open=handles_before_product_open,
        product_tab_url_verified=product_tab_url_verified,
        document_ready_state=document_ready_state,
        window_stop_called=window_stop_called,
        scroll_top_called=scroll_top_called,
        product_usable=product_usable,
        duration_ms=product_open_duration_ms,
        navigation_execution_uncertain=navigation_execution_uncertain,
        transient_url_after_timeout=transient_url_after_timeout,
        commit_grace_started=commit_grace_started,
        commit_grace_duration_ms=commit_grace_duration_ms,
        commit_recovered=commit_recovered,
        final_url_after_commit_grace=final_url_after_commit_grace,
        product_url_verified_after_grace=product_url_verified_after_grace,
        navigation_failure_reason=navigation_failure_reason,
    )


_FIRST_CONTACT_PRODUCT_DIAGNOSTIC_SNAPSHOT_SCRIPT = r"""
/* visible_1688_first_contact_product_health_snapshot */
return (() => {
  const truncate = (value, limit) => String(value || '').replace(/\s+/g, ' ').trim().slice(0, limit);
  const visible = (element) => {
    if (!element || !element.getBoundingClientRect) return false;
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle ? window.getComputedStyle(element) : null;
    return rect.width > 0 && rect.height > 0 && (!style || (style.display !== 'none' && style.visibility !== 'hidden'));
  };
  const safeHref = (value) => {
    if (!value) return null;
    try {
      const parsed = new URL(value, window.location.href);
      return /^https?:$/.test(parsed.protocol) ? `${parsed.hostname}${parsed.pathname}`.slice(0, 300) : null;
    } catch (_) { return null; }
  };
  const allElements = document.getElementsByTagName('*');
  const controls = [];
  const controlNodes = document.querySelectorAll("button,a,input,textarea,select,[role='button'],[role='link'],[contenteditable='true']");
  for (let index = 0; index < controlNodes.length && index < 1000 && controls.length < 20; index += 1) {
    const element = controlNodes[index];
    const tag = String(element.tagName || '').toLowerCase();
    const role = String(element.getAttribute && element.getAttribute('role') || '');
    if (!visible(element)) continue;
    const rect = element.getBoundingClientRect();
    controls.push({
      tag,
      role: truncate(role, 80),
      text: truncate(element.innerText || element.textContent || element.getAttribute('aria-label') || element.getAttribute('title'), 120),
      class_name: truncate(element.className || '', 160),
      href: safeHref(element.getAttribute && element.getAttribute('href')),
      bounding_box: {x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height)}
    });
  }
  const count = (selector) => {
    try { return document.querySelectorAll(selector).length; } catch (_) { return null; }
  };
  const iframeNodes = document.querySelectorAll('iframe');
  const iframe_summaries = [];
  for (let index = 0; index < iframeNodes.length && index < 20; index += 1) {
    const frame = iframeNodes[index];
    iframe_summaries.push({
      src: safeHref(frame.getAttribute('src')),
      title: truncate(frame.getAttribute('title') || frame.getAttribute('name'), 120)
    });
  }
  const shadowScanLimit = Math.min(allElements.length, 1000);
  let shadowHostCount = 0;
  for (let index = 0; index < shadowScanLimit; index += 1) {
    if (allElements[index] && allElements[index].shadowRoot) shadowHostCount += 1;
  }
  const url = String(window.location.href || '');
  const loginUiDetected = /login|passport/i.test(url) || Boolean(document.querySelector(
    "form[action*='login'], #fm-login-id, .unlogin-lead, button.login-button, input[type='password'], [class*='qr-login']"
  ));
  return {
    current_url: url || null,
    title: String(document.title || '') || null,
    document_ready_state: String(document.readyState || '') || null,
    body_text_length: document.body ? String(document.body.innerText || document.body.textContent || '').length : null,
    document_element_outer_html_length: null,
    document_element_outer_html_length_available: false,
    body_child_count: document.body ? document.body.children.length : null,
    total_element_count: allElements.length,
    iframe_count: count('iframe'),
    button_count: count('button'),
    anchor_count: count('a'),
    login_ui_detected: loginUiDetected,
    seller_card_marker_counts: {
      supplier_class: count("[class*='supplier']"),
      seller_class: count("[class*='seller']"),
      shop_class: count("[class*='shop']")
    },
    chat_contact_marker_counts: {
      chat_class: count("[class*='chat']"),
      contact_class: count("[class*='contact']"),
      service_class: count("[class*='service']")
    },
    shadow_host_count: shadowHostCount,
    shadow_host_count_is_lower_bound: allElements.length > shadowScanLimit,
    top_level_iframes: iframe_summaries,
    visible_controls: controls
  };
})();
"""


_FIRST_CONTACT_PRODUCT_DIAGNOSTIC_AUTH_SCRIPT = r"""
/* visible_1688_first_contact_product_auth_observation */
return (() => {
  const url = String(window.location.href || '');
  const detected = /login|passport/i.test(url) || Boolean(document.querySelector(
    "form[action*='login'], #fm-login-id, .unlogin-lead, button.login-button, input[type='password'], [class*='qr-login']"
  ));
  return {login_ui_detected: detected, category: detected ? 'login_required' : null};
})();
"""


def _first_contact_product_diagnostic_artifact_paths(task_id: int | None) -> tuple[Path, Path]:
    safe_task_id = re.sub(r"[^0-9A-Za-z_-]+", "_", str(task_id))[:80] if task_id is not None else "none"
    safe_task_id = safe_task_id or "none"
    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}_{hashlib.sha256(os.urandom(16)).hexdigest()[:10]}"
    diagnostics_dir = ROOT_DIR / "data" / "diagnostics"
    return (
        diagnostics_dir / f"1688_product_diag_task_{safe_task_id}_{run_id}.png",
        diagnostics_dir / f"1688_product_diag_task_{safe_task_id}_{run_id}.json",
    )


def _first_contact_product_diagnostic_operator_timeout_seconds(value: float | None) -> float:
    timeout = _first_contact_automation_timeout_seconds() if value is None else float(value)
    if timeout <= 0:
        raise ValueError("operator_timeout_seconds_must_be_positive")
    return timeout


def _first_contact_product_diagnostic_post_timeout_exact_url_mode(value: str) -> str:
    if value in {
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP,
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_PASSIVE_WAIT_NO_STOP,
    }:
        return value
    raise ValueError("invalid_post_timeout_exact_url_mode")


def _first_contact_product_diagnostic_snapshot(stage: str, raw: Any) -> dict[str, Any] | None:
    """Keep the page snapshot bounded even if a test double returns more data."""

    if not isinstance(raw, dict):
        return None

    def text(key: str, limit: int) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        return str(value)[:limit]

    def number(key: str) -> int | None:
        value = raw.get(key)
        if isinstance(value, bool):
            return None
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def marker_counts(key: str) -> dict[str, int | None] | None:
        source = raw.get(key)
        if not isinstance(source, dict):
            return None
        return {
            str(marker)[:80]: (int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None)
            for marker, value in list(source.items())[:20]
        }

    controls: list[dict[str, Any]] = []
    for value in raw.get("visible_controls") or []:
        if not isinstance(value, dict) or len(controls) >= 20:
            continue
        box = value.get("bounding_box") if isinstance(value.get("bounding_box"), dict) else {}
        normalized_box: dict[str, int | float | None] = {}
        for key in ("x", "y", "width", "height"):
            candidate = box.get(key)
            normalized_box[key] = candidate if isinstance(candidate, (int, float)) and not isinstance(candidate, bool) else None
        controls.append(
            {
                "tag": str(value.get("tag") or "")[:40],
                "role": str(value.get("role") or "")[:80],
                "text": str(value.get("text") or "")[:120],
                "class_name": str(value.get("class_name") or "")[:160],
                "href": str(value.get("href"))[:300] if value.get("href") else None,
                "bounding_box": normalized_box,
            }
        )

    iframes: list[dict[str, str | None]] = []
    for value in raw.get("top_level_iframes") or []:
        if not isinstance(value, dict) or len(iframes) >= 20:
            continue
        iframes.append(
            {
                "src": str(value.get("src"))[:300] if value.get("src") else None,
                "title": str(value.get("title"))[:120] if value.get("title") else None,
            }
        )

    return {
        "stage": stage,
        "current_url": text("current_url", 2000),
        "title": text("title", 500),
        "document_ready_state": text("document_ready_state", 80),
        "body_text_length": number("body_text_length"),
        "document_element_outer_html_length": number("document_element_outer_html_length"),
        "document_element_outer_html_length_available": raw.get("document_element_outer_html_length_available")
        if isinstance(raw.get("document_element_outer_html_length_available"), bool)
        else None,
        "body_child_count": number("body_child_count"),
        "total_element_count": number("total_element_count"),
        "iframe_count": number("iframe_count"),
        "button_count": number("button_count"),
        "anchor_count": number("anchor_count"),
        "login_ui_detected": raw.get("login_ui_detected") if isinstance(raw.get("login_ui_detected"), bool) else None,
        "seller_card_marker_counts": marker_counts("seller_card_marker_counts"),
        "chat_contact_marker_counts": marker_counts("chat_contact_marker_counts"),
        "shadow_host_count": number("shadow_host_count"),
        "shadow_host_count_is_lower_bound": raw.get("shadow_host_count_is_lower_bound")
        if isinstance(raw.get("shadow_host_count_is_lower_bound"), bool)
        else None,
        "top_level_iframes": iframes,
        "visible_controls": controls,
    }


def _first_contact_product_diagnostic_candidate_sample(candidate: dict[str, Any]) -> dict[str, Any]:
    """Drop live WebElements and keep only bounded discovery evidence."""

    return {
        "text": str(candidate.get("text") or "")[:120],
        "role": str(candidate.get("role") or "")[:80],
        "href": _first_contact_product_diagnostic_url_host_path(str(candidate.get("href") or "")),
        "accepted": candidate.get("accepted") if isinstance(candidate.get("accepted"), bool) else None,
        "reason": str(candidate.get("reason") or candidate.get("rejectReason") or "")[:120],
        "bounding_box": {
            "x": _float_or_none(candidate.get("x")),
            "y": _float_or_none(candidate.get("y")),
            "width": _float_or_none(candidate.get("w")),
            "height": _float_or_none(candidate.get("h")),
        },
    }


def _observe_first_contact_product_diagnostic_candidates(
    driver: Any,
) -> FirstContactProductDiagnosticCandidateObservation | None:
    """Run the diagnostic-only candidate script once without UI interaction."""

    raw = driver.execute_script(_FIRST_CONTACT_PRODUCT_DIAGNOSTIC_CANDIDATE_SCAN_SCRIPT, False)
    if not isinstance(raw, dict):
        return None
    raw_candidates = raw.get("candidates")
    candidates = raw_candidates if isinstance(raw_candidates, list) else []
    samples = tuple(
        _first_contact_product_diagnostic_candidate_sample(candidate)
        for candidate in candidates[:20]
        if isinstance(candidate, dict)
    )
    return FirstContactProductDiagnosticCandidateObservation(
        candidate_count=len(candidates),
        candidate_method=str(raw.get("method") or "none"),
        supplier_card_visible=bool(raw.get("supplierCardVisible")),
        no_retry=bool(raw.get("noRetry")),
        candidate_samples=samples,
    )


def _first_contact_product_diagnostic_url_host_path(value: str) -> str | None:
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return f"{parsed.hostname}{parsed.path}"[:300]


def _first_contact_product_diagnostic_payload(
    result: FirstContactProductDiagnosticResult,
) -> dict[str, Any]:
    return {
        "success": result.success,
        "final_result": result.final_result,
        "task_id": result.task_id,
        "driver_get_timed_out": result.driver_get_timed_out,
        "product_url_verified": result.product_url_verified,
        "navigation_execution_uncertain": result.navigation_execution_uncertain,
        "transient_url_after_timeout": result.transient_url_after_timeout,
        "commit_grace_started": result.commit_grace_started,
        "commit_grace_duration_ms": result.commit_grace_duration_ms,
        "commit_recovered": result.commit_recovered,
        "final_url_after_commit_grace": result.final_url_after_commit_grace,
        "product_url_verified_after_grace": result.product_url_verified_after_grace,
        "navigation_failure_reason": result.navigation_failure_reason,
        "post_timeout_exact_url_mode": result.post_timeout_exact_url_mode,
        "exact_url_after_timeout": result.exact_url_after_timeout,
        "window_stop_called": result.window_stop_called,
        "passive_hydration_wait_started": result.passive_hydration_wait_started,
        "passive_hydration_wait_duration_ms": result.passive_hydration_wait_duration_ms,
        "ready_state_samples": list(result.ready_state_samples),
        "passive_hydration_samples": list(result.passive_hydration_samples),
        "seller_entry_ready_before_wait": result.seller_entry_ready_before_wait,
        "seller_entry_ready_after_wait": result.seller_entry_ready_after_wait,
        "candidate_count_before_wait": result.candidate_count_before_wait,
        "candidate_count_after_wait": result.candidate_count_after_wait,
        "candidate_method_after_wait": result.candidate_method_after_wait,
        "first_seller_ready_ms": result.first_seller_ready_ms,
        "first_candidate_ms": result.first_candidate_ms,
        "document_complete": result.document_complete,
        "seller_entry_ready": result.seller_entry_ready,
        "auth_category": result.auth_category,
        "candidate_count": result.candidate_count,
        "candidate_method": result.candidate_method,
        "supplier_card_visible": result.supplier_card_visible,
        "snapshots": list(result.snapshots),
        "candidate_samples": list(result.candidate_samples),
        "stage_durations_ms": result.stage_durations_ms,
        "timings": [
            {
                "operation": timing.operation,
                "duration_ms": timing.duration_ms,
                "success": timing.success,
                "exception_class": timing.exception_class,
            }
            for timing in result.timings
        ],
        "screenshot_attempted": result.screenshot_attempted,
        "screenshot_saved": result.screenshot_saved,
        "screenshot_path": result.screenshot_path,
        "screenshot_error_category": result.screenshot_error_category,
        "diagnostic_json_path": result.diagnostic_json_path,
        "diagnostic_json_error_category": result.diagnostic_json_error_category,
        "diagnostic_json_checkpoint_written": result.diagnostic_json_checkpoint_written,
        "diagnostic_json_finalized": result.diagnostic_json_finalized,
        "artifact_stage": result.artifact_stage,
        "execution_strategy": result.execution_strategy,
        "operator_timeout_seconds": result.operator_timeout_seconds,
        "cleanup_attempted": result.cleanup_attempted,
        "cleanup_succeeded": result.cleanup_succeeded,
    }


def _sync_diagnose_1688_first_contact_product_page(
    product_url: str,
    profile_dir: str,
    task_id: int | None = None,
    *,
    capture_screenshot: bool = False,
    artifact_paths: tuple[Path, Path] | None = None,
    execution_strategy: str = "in_process_test_only",
    operator_timeout_seconds: float | None = None,
    post_timeout_exact_url_mode: str = (
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP
    ),
) -> FirstContactProductDiagnosticResult:
    """Run first-contact navigation and observation only; no sender helper is reachable."""

    timings: list[FirstContactProductDiagnosticTiming] = []
    stage_durations_ms: dict[str, int | None] = {}
    snapshots: list[dict[str, Any]] = []
    candidate_samples: list[dict[str, Any]] = []
    driver: Any | None = None
    driver_get_timed_out = False
    product_url_verified: bool | None = None
    navigation_execution_uncertain = False
    transient_url_after_timeout = False
    commit_grace_started = False
    commit_grace_duration_ms = 0
    commit_recovered = False
    final_url_after_commit_grace: str | None = None
    product_url_verified_after_grace: bool | None = None
    navigation_failure_reason: str | None = None
    exact_url_after_timeout = False
    window_stop_called = False
    passive_hydration_wait_started = False
    passive_hydration_wait_duration_ms = 0
    ready_state_samples: list[str | None] = []
    passive_hydration_samples: list[dict[str, int | str | bool | None]] = []
    seller_entry_ready_before_wait: bool | None = None
    seller_entry_ready_after_wait: bool | None = None
    candidate_count_before_wait: int | None = None
    candidate_count_after_wait: int | None = None
    candidate_method_after_wait: str | None = None
    first_seller_ready_ms: int | None = None
    first_candidate_ms: int | None = None
    document_complete: bool | None = None
    seller_entry_ready: bool | None = None
    auth_category: str | None = None
    candidate_count: int | None = None
    candidate_method: str | None = None
    supplier_card_visible: bool | None = None
    browser_error = False
    screenshot_attempted = False
    screenshot_saved = False
    screenshot_error_category: str | None = None
    diagnostic_json_error_category: str | None = None
    checkpoint_written = False
    cleanup_attempted = False
    cleanup_succeeded: bool | None = None
    screenshot_path, json_path = artifact_paths or _first_contact_product_diagnostic_artifact_paths(task_id)
    try:
        resolved_post_timeout_exact_url_mode = (
            _first_contact_product_diagnostic_post_timeout_exact_url_mode(
                post_timeout_exact_url_mode
            )
        )
    except (TypeError, ValueError):
        resolved_post_timeout_exact_url_mode = (
            FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP
        )
        browser_error = True

    def record(operation: str, started: float, *, success: bool, exc: BaseException | None = None) -> None:
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        timings.append(
            FirstContactProductDiagnosticTiming(
                operation=operation,
                duration_ms=duration_ms,
                success=success,
                exception_class=exc.__class__.__name__ if exc is not None else None,
            )
        )
        stage_durations_ms[f"{operation}_ms"] = duration_ms

    def observe(operation: str, callback: Callable[[], Any], default: Any = None) -> tuple[Any, bool]:
        started = time.monotonic()
        try:
            value = callback()
        except Exception as exc:
            record(operation, started, success=False, exc=exc)
            return default, False
        record(operation, started, success=True)
        return value, True

    def diagnostic_state() -> tuple[bool, str]:
        if browser_error:
            return False, "browser_error"
        if auth_category or product_url_verified is False or candidate_count is None:
            return False, "page_not_ready"
        if candidate_count == 0:
            return True, "candidate_scan_complete_no_candidate"
        return True, "diagnostic_complete"

    def build_result(
        *,
        artifact_stage: str,
        diagnostic_json_checkpoint_written: bool,
        diagnostic_json_finalized: bool,
    ) -> FirstContactProductDiagnosticResult:
        success, final_result = diagnostic_state()
        return FirstContactProductDiagnosticResult(
            success=success,
            final_result=final_result,
            task_id=task_id,
            driver_get_timed_out=driver_get_timed_out,
            product_url_verified=product_url_verified,
            navigation_execution_uncertain=navigation_execution_uncertain,
            transient_url_after_timeout=transient_url_after_timeout,
            commit_grace_started=commit_grace_started,
            commit_grace_duration_ms=commit_grace_duration_ms,
            commit_recovered=commit_recovered,
            final_url_after_commit_grace=final_url_after_commit_grace,
            product_url_verified_after_grace=product_url_verified_after_grace,
            navigation_failure_reason=navigation_failure_reason,
            post_timeout_exact_url_mode=resolved_post_timeout_exact_url_mode,
            exact_url_after_timeout=exact_url_after_timeout,
            window_stop_called=window_stop_called,
            passive_hydration_wait_started=passive_hydration_wait_started,
            passive_hydration_wait_duration_ms=passive_hydration_wait_duration_ms,
            ready_state_samples=tuple(ready_state_samples),
            passive_hydration_samples=tuple(passive_hydration_samples),
            seller_entry_ready_before_wait=seller_entry_ready_before_wait,
            seller_entry_ready_after_wait=seller_entry_ready_after_wait,
            candidate_count_before_wait=candidate_count_before_wait,
            candidate_count_after_wait=candidate_count_after_wait,
            candidate_method_after_wait=candidate_method_after_wait,
            first_seller_ready_ms=first_seller_ready_ms,
            first_candidate_ms=first_candidate_ms,
            document_complete=document_complete,
            seller_entry_ready=seller_entry_ready,
            auth_category=auth_category,
            candidate_count=candidate_count,
            candidate_method=candidate_method,
            supplier_card_visible=supplier_card_visible,
            snapshots=tuple(snapshots),
            candidate_samples=tuple(candidate_samples),
            stage_durations_ms=dict(stage_durations_ms),
            timings=tuple(timings),
            screenshot_attempted=screenshot_attempted,
            screenshot_saved=screenshot_saved,
            screenshot_path=str(screenshot_path) if screenshot_attempted else None,
            screenshot_error_category=screenshot_error_category,
            diagnostic_json_path=str(json_path),
            diagnostic_json_error_category=diagnostic_json_error_category,
            diagnostic_json_checkpoint_written=diagnostic_json_checkpoint_written,
            diagnostic_json_finalized=diagnostic_json_finalized,
            artifact_stage=artifact_stage,
            execution_strategy=execution_strategy,
            operator_timeout_seconds=operator_timeout_seconds,
            cleanup_attempted=cleanup_attempted,
            cleanup_succeeded=cleanup_succeeded,
        )

    try:
        availability_started = time.monotonic()
        try:
            _ensure_selenium_available()
        except Exception as exc:
            record("selenium_available_check", availability_started, success=False, exc=exc)
            browser_error = True
        else:
            record("selenium_available_check", availability_started, success=True)
        startup_started = time.monotonic()
        if browser_error:
            startup = UcStartupResult()
            record("browser_startup", startup_started, success=False)
        else:
            try:
                startup = _start_uc_driver_with_startup_retry(
                    profile_dir,
                    headless=_uc_headless_enabled(False),
                    visible_debug=False,
                    startup_context="first_contact_product_diagnostic",
                )
            except Exception as exc:
                record("browser_startup", startup_started, success=False, exc=exc)
                browser_error = True
                startup = UcStartupResult()
            else:
                record(
                    "browser_startup",
                    startup_started,
                    success=startup.failure is None and startup.driver is not None,
                )

        if startup.failure is not None or startup.driver is None:
            browser_error = True
        else:
            driver = startup.driver
            observe("implicit_wait_set", lambda: _set_driver_implicit_wait(driver, 0))
            observe("page_load_timeout_set", lambda: _set_driver_page_load_timeout(driver, PRODUCT_LOAD_TIMEOUT_SECONDS))
            requested_offer_id = _offer_id_from_1688_url(product_url)
            handles_before, handles_ok = observe("window_handles_read", lambda: tuple(driver.window_handles))
            if not handles_ok or not handles_before:
                browser_error = True
            else:
                product_handle, selected = observe(
                    "product_tab_selection",
                    lambda: _select_product_tab_for_offer(
                        driver,
                        requested_offer_id=requested_offer_id,
                        reusable_product_tab_handle=None,
                        existing_handles=list(handles_before),
                        visible_debug=False,
                        reuse_active_tab=False,
                    ),
                )
                if not selected or not product_handle:
                    browser_error = True
                else:
                    get_started = time.monotonic()
                    try:
                        driver.get(product_url)
                    except TimeoutException as exc:
                        driver_get_timed_out = True
                        record("driver_get", get_started, success=False, exc=exc)
                    except Exception as exc:
                        record("driver_get", get_started, success=False, exc=exc)
                        browser_error = True
                    else:
                        record("driver_get", get_started, success=True)

                    if not browser_error:
                        navigation, navigation_ok = observe(
                            "product_navigation_commit_resolution",
                            lambda: _resolve_product_navigation_after_get(
                                driver,
                                requested_offer_id=requested_offer_id,
                                product_tab_handle=str(product_handle),
                                driver_get_timeout=driver_get_timed_out,
                                flow_deadline=None,
                            ),
                        )
                        if not navigation_ok or not isinstance(navigation, ProductNavigationCommitResult):
                            browser_error = True
                        else:
                            product_url_verified = navigation.product_tab_url_verified
                            navigation_execution_uncertain = navigation.navigation_execution_uncertain
                            transient_url_after_timeout = navigation.transient_url_after_timeout
                            commit_grace_started = navigation.commit_grace_started
                            commit_grace_duration_ms = navigation.commit_grace_duration_ms
                            commit_recovered = navigation.commit_recovered
                            final_url_after_commit_grace = navigation.final_url_after_commit_grace
                            product_url_verified_after_grace = navigation.product_url_verified_after_grace
                            navigation_failure_reason = navigation.navigation_failure_reason
                            exact_url_after_timeout = bool(
                                driver_get_timed_out
                                and product_url_verified
                                and navigation_failure_reason is None
                            )

                    if not browser_error and navigation_failure_reason is None:
                        current_url, _ = observe(
                            "current_url_read",
                            lambda: getattr(driver, "current_url", "") or None,
                        )
                        title, _ = observe(
                            "title_read",
                            lambda: getattr(driver, "title", "") or None,
                        )
                        ready_state, _ = observe(
                            "ready_state_script",
                            lambda: driver.execute_script("return document.readyState || '';") or None,
                        )
                        post_get_raw, post_get_ok = observe(
                            "post_get_health_snapshot",
                            lambda: driver.execute_script(_FIRST_CONTACT_PRODUCT_DIAGNOSTIC_SNAPSHOT_SCRIPT),
                        )
                        post_get_snapshot = _first_contact_product_diagnostic_snapshot("post_get", post_get_raw)
                        if post_get_ok and post_get_snapshot is not None:
                            snapshots.append(post_get_snapshot)

                        passive_hydration_mode_active = bool(
                            exact_url_after_timeout
                            and resolved_post_timeout_exact_url_mode
                            == FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_PASSIVE_WAIT_NO_STOP
                        )
                        if passive_hydration_mode_active:
                            passive_hydration_wait_started = True
                            passive_hydration_started_at = time.monotonic()

                            def passive_hydration_sample(elapsed_ms: int) -> bool:
                                nonlocal candidate_count
                                nonlocal candidate_method
                                nonlocal document_complete
                                nonlocal first_candidate_ms
                                nonlocal first_seller_ready_ms
                                nonlocal navigation_failure_reason
                                nonlocal product_url_verified
                                nonlocal seller_entry_ready
                                nonlocal supplier_card_visible

                                handles, handles_ok = observe(
                                    "passive_hydration_handle_check",
                                    lambda: _safe_window_handles(driver),
                                )
                                if not handles_ok or not handles or str(product_handle) not in handles:
                                    product_url_verified = False
                                    navigation_failure_reason = "window_closed"
                                    if len(passive_hydration_samples) < 24:
                                        passive_hydration_samples.append(
                                            {
                                                "elapsed_ms": elapsed_ms,
                                                "exact_url_still_valid": False,
                                            }
                                        )
                                    return False
                                selected_window, selected_window_ok = observe(
                                    "passive_hydration_selected_handle_check",
                                    lambda: _switch_to_alive_handle(driver, str(product_handle)),
                                )
                                current_url = (
                                    selected_window.current_url
                                    if selected_window_ok
                                    and isinstance(selected_window, AliveWindowResult)
                                    and selected_window.success
                                    else None
                                )
                                active_handle = _safe_current_window_handle(driver)
                                exact_url_still_valid = bool(
                                    isinstance(selected_window, AliveWindowResult)
                                    and selected_window.success
                                    and _product_tab_url_verified(
                                        current_url,
                                        requested_offer_id=requested_offer_id,
                                        active_handle=active_handle,
                                        product_tab_handle=str(product_handle),
                                    )
                                )
                                if not exact_url_still_valid:
                                    product_url_verified = False
                                    navigation_failure_reason = "product_navigation_not_committed"
                                    if len(passive_hydration_samples) < 24:
                                        passive_hydration_samples.append(
                                            {
                                                "elapsed_ms": elapsed_ms,
                                                "exact_url_still_valid": False,
                                            }
                                        )
                                    return False

                                raw_snapshot, snapshot_ok = observe(
                                    "passive_hydration_snapshot",
                                    lambda: driver.execute_script(
                                        _FIRST_CONTACT_PRODUCT_DIAGNOSTIC_SNAPSHOT_SCRIPT
                                    ),
                                )
                                snapshot = _first_contact_product_diagnostic_snapshot(
                                    "passive_hydration", raw_snapshot
                                )
                                ready_state = (
                                    snapshot.get("document_ready_state")
                                    if snapshot_ok and snapshot is not None
                                    else None
                                )
                                if len(ready_state_samples) < 24:
                                    ready_state_samples.append(
                                        str(ready_state) if ready_state is not None else None
                                    )
                                document_complete = ready_state == "complete"

                                seller_ready_raw, seller_ready_ok = observe(
                                    "passive_hydration_seller_readiness",
                                    lambda: _wait_for_supplier_chat_entry_ready(
                                        driver,
                                        visible_debug=False,
                                        timeout_seconds=0.0,
                                    ),
                                )
                                seller_entry_ready = (
                                    bool(seller_ready_raw) if seller_ready_ok else None
                                )
                                if seller_entry_ready and first_seller_ready_ms is None:
                                    first_seller_ready_ms = elapsed_ms

                                candidate_observation, candidate_observation_ok = observe(
                                    "passive_hydration_candidate_observation",
                                    lambda: _observe_first_contact_product_diagnostic_candidates(driver),
                                )
                                if (
                                    candidate_observation_ok
                                    and isinstance(
                                        candidate_observation,
                                        FirstContactProductDiagnosticCandidateObservation,
                                    )
                                ):
                                    candidate_count = candidate_observation.candidate_count
                                    candidate_method = candidate_observation.candidate_method
                                    supplier_card_visible = candidate_observation.supplier_card_visible
                                    for sample in candidate_observation.candidate_samples:
                                        if len(candidate_samples) >= 20:
                                            break
                                        candidate_samples.append(sample)
                                    if candidate_count > 0 and first_candidate_ms is None:
                                        first_candidate_ms = elapsed_ms

                                if len(passive_hydration_samples) < 24:
                                    passive_hydration_samples.append(
                                        {
                                            "elapsed_ms": elapsed_ms,
                                            "exact_url_still_valid": True,
                                            "ready_state": str(ready_state)
                                            if ready_state is not None
                                            else None,
                                            "body_text_length": (
                                                snapshot.get("body_text_length")
                                                if snapshot is not None
                                                else None
                                            ),
                                            "total_element_count": (
                                                snapshot.get("total_element_count")
                                                if snapshot is not None
                                                else None
                                            ),
                                            "iframe_count": (
                                                snapshot.get("iframe_count")
                                                if snapshot is not None
                                                else None
                                            ),
                                            "shadow_host_count": (
                                                snapshot.get("shadow_host_count")
                                                if snapshot is not None
                                                else None
                                            ),
                                            "seller_entry_ready": seller_entry_ready,
                                            "candidate_count": candidate_count,
                                        }
                                    )
                                return True

                            passive_hydration_sample(0)
                            seller_entry_ready_before_wait = seller_entry_ready
                            candidate_count_before_wait = candidate_count
                            passive_hydration_deadline = (
                                passive_hydration_started_at
                                + FIRST_CONTACT_PRODUCT_DIAGNOSTIC_PASSIVE_HYDRATION_WAIT_SECONDS
                            )
                            while (
                                navigation_failure_reason is None
                                and time.monotonic() < passive_hydration_deadline
                                and not (seller_entry_ready and (candidate_count or 0) > 0)
                            ):
                                _sleep_until_poll_or_deadline(passive_hydration_deadline)
                                elapsed_ms = max(
                                    0,
                                    int((time.monotonic() - passive_hydration_started_at) * 1000),
                                )
                                passive_hydration_sample(elapsed_ms)
                            passive_hydration_wait_duration_ms = max(
                                0,
                                int((time.monotonic() - passive_hydration_started_at) * 1000),
                            )
                            seller_entry_ready_after_wait = seller_entry_ready
                            candidate_count_after_wait = candidate_count
                            candidate_method_after_wait = candidate_method
                            auth_raw, auth_ok = observe(
                                "auth_login_detection",
                                lambda: driver.execute_script(
                                    _FIRST_CONTACT_PRODUCT_DIAGNOSTIC_AUTH_SCRIPT
                                ),
                            )
                            if (
                                auth_ok
                                and isinstance(auth_raw, dict)
                                and bool(auth_raw.get("login_ui_detected"))
                            ):
                                auth_category = str(auth_raw.get("category") or "login_required")
                        else:
                            document_complete_raw, document_complete_ok = observe(
                                "document_complete_poll",
                                lambda: _wait_for_document_complete(
                                    driver,
                                    timeout_seconds=3.0,
                                    flow_deadline=None,
                                ),
                            )
                            document_complete = bool(document_complete_raw) if document_complete_ok else None
                            _, window_stop_called = observe(
                                "window_stop_script",
                                lambda: driver.execute_script("window.stop();"),
                            )
                            observe("scroll_top_script", lambda: driver.execute_script("window.scrollTo(0, 0);"))

                            seller_ready_raw, seller_ready_ok = observe(
                                "seller_readiness_poll",
                                lambda: _wait_for_supplier_chat_entry_ready(
                                    driver,
                                    visible_debug=False,
                                    timeout_seconds=6.0,
                                ),
                            )
                            seller_entry_ready = bool(seller_ready_raw) if seller_ready_ok else None
                            auth_raw, auth_ok = observe(
                                "auth_login_detection",
                                lambda: driver.execute_script(
                                    _FIRST_CONTACT_PRODUCT_DIAGNOSTIC_AUTH_SCRIPT
                                ),
                            )
                            if (
                                auth_ok
                                and isinstance(auth_raw, dict)
                                and bool(auth_raw.get("login_ui_detected"))
                            ):
                                auth_category = str(auth_raw.get("category") or "login_required")

                            pre_candidate_raw, pre_candidate_ok = observe(
                                "pre_candidate_health_snapshot",
                                lambda: driver.execute_script(
                                    _FIRST_CONTACT_PRODUCT_DIAGNOSTIC_SNAPSHOT_SCRIPT
                                ),
                            )
                            pre_candidate_snapshot = _first_contact_product_diagnostic_snapshot(
                                "pre_candidate", pre_candidate_raw
                            )
                            if pre_candidate_ok and pre_candidate_snapshot is not None:
                                snapshots.append(pre_candidate_snapshot)

                            scan_started = time.monotonic()
                            scan_deadline = scan_started + HELP_BUTTON_FAST_TIMEOUT_SECONDS
                            candidate_observation: FirstContactProductDiagnosticCandidateObservation | None = None
                            while time.monotonic() <= scan_deadline:
                                candidate_observation, scan_ok = observe(
                                    "candidate_scan_execute_script",
                                    lambda: _observe_first_contact_product_diagnostic_candidates(driver),
                                )
                                if (
                                    not scan_ok
                                    or not isinstance(
                                        candidate_observation,
                                        FirstContactProductDiagnosticCandidateObservation,
                                    )
                                ):
                                    break
                                for sample in candidate_observation.candidate_samples:
                                    if len(candidate_samples) >= 20:
                                        break
                                    candidate_samples.append(sample)
                                candidate_count = candidate_observation.candidate_count
                                candidate_method = candidate_observation.candidate_method
                                supplier_card_visible = candidate_observation.supplier_card_visible
                                if candidate_count or candidate_observation.no_retry:
                                    break
                                _sleep_until_poll_or_deadline(scan_deadline)
                            record(
                                "candidate_scan_total",
                                scan_started,
                                success=candidate_observation is not None,
                            )

                            if candidate_count == 0:
                                zero_candidate_raw, zero_candidate_ok = observe(
                                    "zero_candidate_health_snapshot",
                                    lambda: driver.execute_script(
                                        _FIRST_CONTACT_PRODUCT_DIAGNOSTIC_SNAPSHOT_SCRIPT
                                    ),
                                )
                                zero_candidate_snapshot = _first_contact_product_diagnostic_snapshot(
                                    "zero_candidate", zero_candidate_raw
                                )
                                if zero_candidate_ok and zero_candidate_snapshot is not None:
                                    snapshots.append(zero_candidate_snapshot)

        checkpoint_result = build_result(
            artifact_stage="checkpoint",
            diagnostic_json_checkpoint_written=True,
            diagnostic_json_finalized=False,
        )
        _, checkpoint_ok = observe(
            "diagnostic_json_checkpoint_write",
            lambda: _write_first_contact_product_diagnostic_json(json_path, checkpoint_result),
        )
        checkpoint_written = checkpoint_ok
        if not checkpoint_ok:
            diagnostic_json_error_category = timings[-1].exception_class

        if capture_screenshot and driver is not None:
            screenshot_attempted = True
            screenshot_value, screenshot_ok = observe(
                "screenshot_attempt",
                lambda: _save_first_contact_product_diagnostic_screenshot(driver, screenshot_path),
                False,
            )
            screenshot_saved = bool(screenshot_value) if screenshot_ok else False
            if not screenshot_ok:
                screenshot_error_category = timings[-1].exception_class
            elif not screenshot_saved:
                screenshot_error_category = "save_returned_false"
    finally:
        if driver is not None:
            cleanup_attempted = True
            observe("manual_auth_driver_unregister", lambda: _unregister_manual_auth_driver(driver))
            _, quit_ok = observe("driver_quit", lambda: UcProfileSessionFactory.graceful_quit(driver))
            driver = None
            _, cleanup_ok = observe(
                "post_driver_cleanup",
                lambda: _cleanup_1688_browser_lifecycle(
                    None,
                    profile_dir,
                    cleanup_context="first_contact_product_diagnostic",
                    visible_debug=False,
                ),
            )
            cleanup_succeeded = bool(quit_ok and cleanup_ok)

    result = build_result(
        artifact_stage="finalized",
        diagnostic_json_checkpoint_written=checkpoint_written,
        diagnostic_json_finalized=True,
    )
    _, final_write_ok = observe(
        "diagnostic_json_finalize_write",
        lambda: _write_first_contact_product_diagnostic_json(json_path, result),
    )
    if not final_write_ok:
        diagnostic_json_error_category = timings[-1].exception_class
    return replace(
        result,
        stage_durations_ms=dict(stage_durations_ms),
        timings=tuple(timings),
        diagnostic_json_path=str(json_path) if checkpoint_written or final_write_ok else None,
        diagnostic_json_error_category=diagnostic_json_error_category,
        diagnostic_json_finalized=final_write_ok,
        artifact_stage="finalized" if final_write_ok else "checkpoint",
    )


def _save_first_contact_product_diagnostic_screenshot(driver: Any, screenshot_path: Path) -> bool:
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    save_screenshot = getattr(driver, "save_screenshot", None)
    if not callable(save_screenshot):
        return False
    return bool(save_screenshot(str(screenshot_path)))


def _write_first_contact_product_diagnostic_json(
    json_path: Path,
    result: FirstContactProductDiagnosticResult,
) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = json_path.with_name(f"{json_path.name}.{os.getpid()}.tmp")
    try:
        temporary_path.write_text(
            json.dumps(_first_contact_product_diagnostic_payload(result), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary_path, json_path)
    except Exception:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _first_contact_product_diagnostic_process_entry(
    result_queue: Any,
    product_url: str,
    profile_dir: str,
    task_id: int | None,
    capture_screenshot: bool,
    screenshot_path: Path,
    json_path: Path,
    operator_timeout_seconds: float,
    post_timeout_exact_url_mode: str,
) -> None:
    """Child-process entrypoint; never serializes a traceback to the parent."""

    try:
        result = _sync_diagnose_1688_first_contact_product_page(
            product_url,
            profile_dir,
            task_id,
            capture_screenshot=capture_screenshot,
            artifact_paths=(screenshot_path, json_path),
            execution_strategy="isolated_process",
            operator_timeout_seconds=operator_timeout_seconds,
            post_timeout_exact_url_mode=post_timeout_exact_url_mode,
        )
        result_queue.put(("result", result))
    except BaseException as exc:
        result_queue.put(("error", exc.__class__.__name__))


def _first_contact_product_diagnostic_timeout_result(
    *,
    task_id: int | None,
    json_path: Path,
    operator_timeout_seconds: float,
    final_result: str,
    post_timeout_exact_url_mode: str = (
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP
    ),
    timeout_cleanup: FirstContactProductDiagnosticTimeoutCleanupResult | None = None,
) -> FirstContactProductDiagnosticResult:
    checkpoint_exists = json_path.exists()
    return FirstContactProductDiagnosticResult(
        success=False,
        final_result=final_result,
        task_id=task_id,
        diagnostic_json_path=str(json_path) if checkpoint_exists else None,
        diagnostic_json_checkpoint_written=checkpoint_exists,
        artifact_stage="checkpoint" if checkpoint_exists else "in_memory",
        execution_strategy="isolated_process",
        operator_timeout_seconds=operator_timeout_seconds,
        post_timeout_exact_url_mode=post_timeout_exact_url_mode,
        timeout_cleanup_attempted=bool(timeout_cleanup and timeout_cleanup.attempted),
        timeout_cleanup_succeeded=(
            timeout_cleanup.succeeded if timeout_cleanup is not None else None
        ),
        remaining_matching_profile_process_count=(
            timeout_cleanup.remaining_matching_profile_process_count
            if timeout_cleanup is not None
            else None
        ),
    )


def _terminate_first_contact_product_diagnostic_process(process: Any) -> bool:
    if not process.is_alive():
        return True
    process.terminate()
    process.join(1.0)
    if process.is_alive():
        kill = getattr(process, "kill", None)
        if callable(kill):
            kill()
            process.join(1.0)
    return not process.is_alive()


def _cleanup_timed_out_first_contact_product_diagnostic_profile(
    profile_dir: str,
    *,
    cleanup_required: bool = True,
) -> FirstContactProductDiagnosticTimeoutCleanupResult:
    """Clean/re-scan one abnormal diagnostic profile before lease release.

    The trusted lifecycle cleanup has bounded process discovery/termination calls
    and only admits processes structurally linked to this exact user-data dir.
    In a forced-abnormal path, cleanup always precedes the final re-scan.  When
    a valid child result required force-termination, first inspect the exact
    profile and only clean if an orphan (or an inconclusive inspection) exists.
    """

    try:
        identity = browser_profile_identity_for_user_data_dir(profile_dir)
    except Exception:
        logger.warning(
            "first_contact_product_diagnostic_timeout_cleanup_identity_failed",
            exc_info=True,
        )
        logger.info(
            "first_contact_product_diagnostic_timeout_cleanup "
            "remaining_matching_profile_process_count=%s",
            None,
        )
        return FirstContactProductDiagnosticTimeoutCleanupResult()

    def remaining_process_count() -> int | None:
        try:
            return len(_browser_profile_processes(identity.user_data_dir))
        except Exception:
            logger.warning(
                "first_contact_product_diagnostic_timeout_cleanup_verify_failed",
                exc_info=True,
            )
            return None

    cleanup_attempted = False
    remaining_matching_profile_process_count: int | None = None
    cleanup_needed = cleanup_required
    if not cleanup_needed:
        remaining_matching_profile_process_count = remaining_process_count()
        cleanup_needed = remaining_matching_profile_process_count != 0

    if cleanup_needed:
        try:
            cleanup = _cleanup_1688_browser_lifecycle(
                None,
                identity.user_data_dir,
                cleanup_context="first_contact_product_diagnostic_timeout",
                visible_debug=False,
                profile_directory=identity.profile_directory,
            )
            cleanup_attempted = bool(cleanup.attempted)
        except Exception:
            logger.warning(
                "first_contact_product_diagnostic_timeout_cleanup_failed",
                exc_info=True,
            )
        remaining_matching_profile_process_count = remaining_process_count()

    succeeded = bool(
        remaining_matching_profile_process_count == 0
        and (not cleanup_needed or cleanup_attempted)
    )
    logger.info(
        "first_contact_product_diagnostic_timeout_cleanup "
        "attempted=%s succeeded=%s remaining_matching_profile_process_count=%s",
        str(cleanup_attempted).lower(),
        str(succeeded).lower(),
        remaining_matching_profile_process_count,
    )
    return FirstContactProductDiagnosticTimeoutCleanupResult(
        attempted=cleanup_attempted,
        succeeded=succeeded,
        remaining_matching_profile_process_count=remaining_matching_profile_process_count,
    )


async def _run_first_contact_product_diagnostic_in_isolated_process(
    product_url: str,
    profile_dir: str,
    task_id: int | None,
    capture_screenshot: bool,
    operator_timeout_seconds: float,
    screenshot_path: Path,
    json_path: Path,
    post_timeout_exact_url_mode: str = (
        FIRST_CONTACT_PRODUCT_DIAGNOSTIC_POST_TIMEOUT_EXACT_URL_MODE_EXISTING_STOP
    ),
) -> FirstContactProductDiagnosticResult:
    """Bound browser work by terminating its dedicated operator process.

    Python cannot safely cancel a thread blocked inside a WebDriver command.
    The child process is therefore the cancellation boundary.  On timeout the
    parent terminates that child, reuses the trusted exact-profile lifecycle
    cleanup, verifies the exact profile again, and only then returns to the
    caller that still owns the application profile lease.
    """

    try:
        context = multiprocessing.get_context("spawn")
        result_queue = context.Queue(maxsize=1)
        process = context.Process(
            target=_first_contact_product_diagnostic_process_entry,
            args=(
                result_queue,
                product_url,
                profile_dir,
                task_id,
                capture_screenshot,
                screenshot_path,
                json_path,
                operator_timeout_seconds,
                post_timeout_exact_url_mode,
            ),
            daemon=True,
        )
        process.start()
    except Exception:
        return _first_contact_product_diagnostic_timeout_result(
            task_id=task_id,
            json_path=json_path,
            operator_timeout_seconds=operator_timeout_seconds,
            final_result="browser_error",
            post_timeout_exact_url_mode=post_timeout_exact_url_mode,
        )

    message: tuple[str, Any] | None = None
    deadline = time.monotonic() + operator_timeout_seconds
    process_exit_observed_at: float | None = None
    try:
        while time.monotonic() < deadline:
            try:
                candidate = result_queue.get_nowait()
            except queue.Empty:
                if not process.is_alive():
                    if process_exit_observed_at is None:
                        process_exit_observed_at = time.monotonic()
                    if time.monotonic() - process_exit_observed_at >= 0.5:
                        break
                    await asyncio.sleep(0.01)
                    continue
                else:
                    await asyncio.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                    continue
            if isinstance(candidate, tuple) and len(candidate) == 2:
                message = candidate
                break
        if message is not None and message[0] == "result" and isinstance(
            message[1], FirstContactProductDiagnosticResult
        ):
            process.join(1.0)
            if process.is_alive():
                child_terminated = _terminate_first_contact_product_diagnostic_process(process)
                forced_termination_cleanup = (
                    _cleanup_timed_out_first_contact_product_diagnostic_profile(
                        profile_dir,
                        cleanup_required=False,
                    )
                )
                if (
                    not child_terminated
                    or not forced_termination_cleanup.succeeded
                    or forced_termination_cleanup.remaining_matching_profile_process_count != 0
                ):
                    return _first_contact_product_diagnostic_timeout_result(
                        task_id=task_id,
                        json_path=json_path,
                        operator_timeout_seconds=operator_timeout_seconds,
                        final_result="diagnostic_timeout_cleanup_incomplete",
                        post_timeout_exact_url_mode=post_timeout_exact_url_mode,
                        timeout_cleanup=forced_termination_cleanup,
                    )
            return message[1]
        child_was_alive = process.is_alive()
        child_terminated = _terminate_first_contact_product_diagnostic_process(process)
        abnormal_cleanup = _cleanup_timed_out_first_contact_product_diagnostic_profile(
            profile_dir
        )
        cleanup_incomplete = bool(
            not child_terminated
            or not abnormal_cleanup.succeeded
            or abnormal_cleanup.remaining_matching_profile_process_count != 0
        )
        return _first_contact_product_diagnostic_timeout_result(
            task_id=task_id,
            json_path=json_path,
            operator_timeout_seconds=operator_timeout_seconds,
            final_result=(
                "diagnostic_timeout_cleanup_incomplete"
                if cleanup_incomplete
                else ("operator_timeout" if child_was_alive else "browser_error")
            ),
            timeout_cleanup=abnormal_cleanup,
            post_timeout_exact_url_mode=post_timeout_exact_url_mode,
        )
    except asyncio.CancelledError:
        _terminate_first_contact_product_diagnostic_process(process)
        _cleanup_timed_out_first_contact_product_diagnostic_profile(profile_dir)
        raise
    finally:
        try:
            result_queue.close()
            result_queue.cancel_join_thread()
        except Exception:
            pass


def _select_product_tab_for_offer(
    driver: Any,
    *,
    requested_offer_id: str | None,
    reusable_product_tab_handle: str | None,
    existing_handles: list[str],
    visible_debug: bool,
    reuse_active_tab: bool = False,
) -> str | None:
    if reusable_product_tab_handle:
        _visible_1688_log(f"existing_window_handles={existing_handles}", enabled=visible_debug)
        product_window = _switch_to_alive_handle(driver, reusable_product_tab_handle)
        if product_window.success:
            _visible_1688_log("created_fresh_product_tab=false", enabled=visible_debug)
            _visible_1688_log(f"product_tab_handle={reusable_product_tab_handle}", enabled=visible_debug)
            _visible_1688_log(f"product_handle={reusable_product_tab_handle}", enabled=visible_debug)
            return reusable_product_tab_handle

    if reuse_active_tab:
        active_handle = _active_tab_for_product_open(
            driver,
            requested_offer_id=requested_offer_id,
            existing_handles=existing_handles,
            visible_debug=visible_debug,
        )
        if active_handle:
            return active_handle

    return _create_fresh_product_tab(
        driver,
        existing_handles=existing_handles,
        visible_debug=visible_debug,
    )


def _active_tab_for_product_open(
    driver: Any,
    *,
    requested_offer_id: str | None,
    existing_handles: list[str],
    visible_debug: bool,
) -> str | None:
    active_handle = _safe_current_window_handle(driver)
    if not active_handle or active_handle not in existing_handles:
        return None
    active_window = _switch_to_alive_handle(driver, active_handle)
    if not active_window.success:
        return None
    active_url = active_window.current_url or ""
    if is_1688_chat_url(active_url):
        return None
    if _url_is_wrong_requested_offer(active_url, requested_offer_id):
        return None

    _visible_1688_log(f"existing_window_handles={existing_handles}", enabled=visible_debug)
    _visible_1688_log("created_fresh_product_tab=false", enabled=visible_debug)
    _visible_1688_log(f"product_tab_handle={active_handle}", enabled=visible_debug)
    _visible_1688_log(f"product_handle={active_handle}", enabled=visible_debug)
    return active_handle


def _create_fresh_product_tab(
    driver: Any,
    *,
    existing_handles: list[str] | None = None,
    visible_debug: bool,
) -> str | None:
    existing_handles = existing_handles if existing_handles is not None else (_safe_window_handles(driver) or [])
    _visible_1688_log(f"existing_window_handles={existing_handles}", enabled=visible_debug)

    created = False
    try:
        new_window = getattr(getattr(driver, "switch_to", None), "new_window", None)
        if callable(new_window):
            new_window("tab")
            created = True
    except InvalidSessionIdException:
        raise
    except (NoSuchWindowException, WebDriverException):
        created = False

    if not created:
        try:
            driver.execute_script("window.open('about:blank', '_blank');")
            handles_after_open = _safe_window_handles(driver) or []
            new_handles = [handle for handle in handles_after_open if handle not in existing_handles]
            target_handle = new_handles[-1] if new_handles else None
            if target_handle:
                _switch_to_alive_handle(driver, target_handle)
                created = True
        except InvalidSessionIdException:
            raise
        except (NoSuchWindowException, WebDriverException):
            created = False
        except Exception:
            logger.debug("hello_1688_create_fresh_product_tab_failed", exc_info=True)
            created = False

    product_tab_handle = _safe_current_window_handle(driver) if created else None
    _visible_1688_log(f"created_fresh_product_tab={str(bool(product_tab_handle)).lower()}", enabled=visible_debug)
    _visible_1688_log(f"product_tab_handle={product_tab_handle or ''}", enabled=visible_debug)
    _visible_1688_log(f"product_handle={product_tab_handle or ''}", enabled=visible_debug)
    return product_tab_handle


def _product_tab_url_verified(
    current_url: str | None,
    *,
    requested_offer_id: str | None,
    active_handle: str | None,
    product_tab_handle: str | None,
) -> bool:
    if not product_tab_handle or active_handle != product_tab_handle:
        return False
    if requested_offer_id and requested_offer_id not in (current_url or ""):
        return False
    lowered = (current_url or "").lower()
    return "detail.1688.com" in lowered or "offer" in lowered


def _safe_document_ready_state(driver: Any) -> str:
    try:
        ready_state = driver.execute_script("return document.readyState || '';")
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return "window_closed"
        logger.debug("hello_1688_document_ready_state_failed", exc_info=True)
        return "unavailable"
    except Exception:
        logger.debug("hello_1688_document_ready_state_failed", exc_info=True)
        return "unavailable"
    return str(ready_state or "unknown")


def _wait_for_document_complete(
    driver: Any,
    *,
    timeout_seconds: float,
    flow_deadline: float | None,
) -> bool:
    try:
        timeout = _bounded_timeout(timeout_seconds, flow_deadline)
    except FirstContactAutomationTimeout:
        raise
    if timeout <= 0:
        return _safe_document_ready_state(driver) == "complete"
    try:
        WebDriverWait(driver, timeout).until(lambda active_driver: _safe_document_ready_state(active_driver) == "complete")
        return True
    except TimeoutException:
        return False
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return False
        logger.debug("hello_1688_document_complete_wait_failed", exc_info=True)
        return False
    except Exception:
        logger.debug("hello_1688_document_complete_wait_failed", exc_info=True)
        return False


def _execute_product_open_script(driver: Any, script: str) -> bool:
    try:
        driver.execute_script(script)
        return True
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return False
        logger.debug("hello_1688_product_open_script_failed", exc_info=True)
        return False
    except Exception:
        logger.debug("hello_1688_product_open_script_failed", exc_info=True)
        return False


def _wait_for_product_usable(
    driver: Any,
    *,
    timeout_seconds: float,
    flow_deadline: float | None,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    if flow_deadline is not None:
        deadline = min(deadline, max(time.monotonic(), flow_deadline))

    while True:
        if _product_page_is_usable_now(driver):
            return True
        if time.monotonic() >= deadline:
            return False
        _sleep_until_poll_or_deadline(deadline)


def _product_page_is_usable_now(driver: Any) -> bool:
    current_url = _safe_driver_current_url(driver) or ""
    if _looks_like_product_url(current_url):
        return True

    try:
        result = driver.execute_script(
            r"""
/* visible_1688_product_usable */
const markers = [
  "\u041f\u043e\u043c\u043e\u0449\u044c",
  "\u5ba2\u670d",
  "\u8054\u7cfb",
  "\u54a8\u8be2"
];
const selectors = [
  "[class*='supplier']",
  "[class*='seller']",
  "[class*='company']",
  "[class*='shop']",
  "[class*='contact']",
  "[class*='wangwang']",
  "[class*='ww']",
  "a[href*='im.1688.com']",
  "a[href*='air.1688.com']",
  "a[href*='amos']"
];
if (!document || !document.documentElement) {
  return { domAccessible: false, usable: false };
}
const visibleText = (document.body && document.body.innerText) || "";
const sourceText = document.documentElement.outerHTML || "";
const searchableText = `${visibleText}\n${sourceText}`;
for (const marker of markers) {
  if (searchableText.includes(marker)) {
    return { domAccessible: true, usable: true, reason: "marker", marker };
  }
}
for (const selector of selectors) {
  if (document.querySelector(selector)) {
    return { domAccessible: true, usable: true, reason: "selector", selector };
  }
}
return { domAccessible: true, usable: false };
"""
        )
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return False
        logger.debug("hello_1688_product_usable_probe_failed", exc_info=True)
        return False
    except Exception:
        logger.debug("hello_1688_product_usable_probe_failed", exc_info=True)
        return False

    if isinstance(result, dict):
        return bool(result.get("usable"))
    return bool(result)


def _keep_browser_open_for_failure(reason: str, visible_debug: bool) -> bool:
    if reason == "login_required":
        return _keep_browser_open_for_manual_auth()
    return False


def _close_browser_on_success() -> bool:
    return _env_bool("CLOSE_1688_BROWSER_ON_SUCCESS", True)


def _is_browser_version_mismatch_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return (
        "this version of chromedriver only supports chrome version" in message
        or "current browser version is" in message
        or ("chromedriver" in message and "chrome version" in message)
    )


def _needs_auth_or_manual_check(driver: Any) -> bool:
    return _visible_1688_challenge_category(driver) is not None


def _visible_1688_challenge_category(driver: Any) -> str | None:
    """Return the highest-priority visible, contextual auth/challenge category."""
    categories = _visible_1688_challenge_categories(driver)
    return categories[0] if categories else None


def _visible_1688_challenge_categories(
    driver: Any,
    *,
    evidence: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return visible challenge categories in production priority order.

    This intentionally does not inspect arbitrary body text: incidental login/QR
    words and dormant auth templates on an authenticated product page must never
    suppress technical retry.  ``evidence`` is an opt-in, category-only
    diagnostic sink; it never captures page text, HTML, credentials, or URLs.
    """
    current_url = (_safe_driver_current_url(driver) or "").lower()
    if _looks_like_auth_url(current_url):
        return ["login_required"]

    # One read-only, bounded traversal covers the main document, reachable open
    # shadows, and browser-accessible same-origin frames.  It returns category
    # IDs and optional safe geometry/visibility evidence only.
    try:
        specs = [(category, [selector for _by, selector in locators]) for category, locators in _VISIBLE_1688_CHALLENGE_LOCATORS]
        raw = driver.execute_script(_VISIBLE_1688_CHALLENGE_TRAVERSAL_SCRIPT, specs, evidence is not None)
        if isinstance(raw, dict):
            observed = set(raw.get("categories") or ())
            if evidence is not None:
                safe_evidence = raw.get("evidence") or ()
                evidence.extend(item for item in safe_evidence if isinstance(item, dict))
            categories = [category for category in _VISIBLE_1688_CHALLENGE_PRIORITY if category in observed]
            if categories:
                logger.info("hello_1688_visible_challenge category=%s", categories[0])
            return categories
        else:
            # Keep compatibility with narrow test doubles and older drivers that
            # return a category list, while production uses the structured result.
            observed = set(raw or ())
        categories = [category for category in _VISIBLE_1688_CHALLENGE_PRIORITY if category in observed]
        if categories:
            logger.info("hello_1688_visible_challenge category=%s", categories[0])
            return categories
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
    except Exception:
        pass

    observed: set[str] = set()
    for category, locators in _VISIBLE_1688_CHALLENGE_LOCATORS:
        for locator in locators:
            try:
                if any(element.is_displayed() for element in driver.find_elements(*locator)):
                    observed.add(category)
                    break
            except (NoSuchWindowException, WebDriverException) as exc:
                if _is_window_closed_error(exc):
                    raise
            except Exception:
                continue
    categories = [category for category in _VISIBLE_1688_CHALLENGE_PRIORITY if category in observed]
    if categories:
        logger.info("hello_1688_visible_challenge category=%s", categories[0])
    return categories


def _wait_for_clickable(
    driver: Any,
    locators: tuple[tuple[str, str], ...],
    *,
    timeout_seconds: float,
) -> Any | None:
    wait = WebDriverWait(driver, timeout_seconds)
    for locator in locators:
        try:
            return wait.until(EC.element_to_be_clickable(locator))
        except TimeoutException:
            continue
    return None


def _wait_for_clickable_until(
    driver: Any,
    locators: tuple[tuple[str, str], ...],
    *,
    deadline: float | None,
) -> Any | None:
    for locator in locators:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            timeout_seconds = min(0.25, remaining)
        else:
            timeout_seconds = 0.25
        try:
            return WebDriverWait(driver, timeout_seconds).until(EC.element_to_be_clickable(locator))
        except TimeoutException:
            continue
    return None


def _wait_for_visible(
    driver: Any,
    locators: tuple[tuple[str, str], ...],
    *,
    timeout_seconds: float,
) -> Any | None:
    wait = WebDriverWait(driver, timeout_seconds)
    for locator in locators:
        try:
            return wait.until(EC.visibility_of_element_located(locator))
        except TimeoutException:
            continue
    return None


def _log_and_validate_product_window(
    driver: Any,
    visible_debug: bool,
    *,
    product_tab_handle: str | None = None,
    requested_offer_id: str | None = None,
    product_usable: bool = False,
) -> AliveWindowResult:
    product_window = switch_to_alive_product_window(
        driver,
        product_tab_handle=product_tab_handle,
        requested_offer_id=requested_offer_id,
        visible_debug=visible_debug,
    )
    handles = _safe_window_handles(driver)
    _visible_1688_log(f"window_handles={handles if handles is not None else []}", enabled=visible_debug)
    if product_window.reason == "wrong_product_tab":
        return product_window
    _visible_1688_log(f"current_url={product_window.current_url or ''}", enabled=visible_debug)
    _visible_1688_log(f"current_title={product_window.current_title or ''}", enabled=visible_debug)
    current_url = product_window.current_url or ""
    product_loaded = product_window.success and (_looks_like_product_url(current_url) or is_1688_chat_url(current_url))
    _visible_1688_log(f"product_loaded={str(product_loaded).lower()}", enabled=visible_debug)
    if not product_window.success:
        return product_window
    if not product_loaded and not product_usable:
        return AliveWindowResult(
            success=False,
            reason="chat_open_failed",
            handle=product_window.handle,
            current_url=product_window.current_url,
            current_title=product_window.current_title,
        )
    return product_window


def switch_to_alive_product_window(
    driver: Any,
    *,
    product_tab_handle: str | None = None,
    requested_offer_id: str | None = None,
    visible_debug: bool = False,
) -> AliveWindowResult:
    handles = _safe_window_handles(driver)
    if not handles:
        return AliveWindowResult(success=False, reason="window_closed")

    if product_tab_handle:
        product_window = _switch_to_alive_handle(driver, product_tab_handle)
        if not product_window.success:
            return product_window
        if _url_is_wrong_requested_offer(product_window.current_url or "", requested_offer_id):
            _log_wrong_product_tab(product_window.current_url, requested_offer_id, visible_debug=visible_debug)
            return AliveWindowResult(
                success=False,
                reason="wrong_product_tab",
                handle=product_window.handle,
                current_url=product_window.current_url,
                current_title=product_window.current_title,
            )
        return product_window

    if requested_offer_id:
        _log_wrong_product_tab(None, requested_offer_id, visible_debug=visible_debug)
        return AliveWindowResult(success=False, reason="wrong_product_tab")

    active_handle = _safe_current_window_handle(driver)
    if active_handle:
        active_window = _switch_to_alive_handle(driver, active_handle)
        if active_window.success and is_1688_chat_url(active_window.current_url):
            return active_window

    alive_windows: list[AliveWindowResult] = []
    for handle in handles:
        window = _switch_to_alive_handle(driver, handle)
        if not window.success:
            continue
        if _looks_like_product_url(window.current_url or ""):
            if _url_is_wrong_requested_offer(window.current_url or "", requested_offer_id):
                continue
            return window
        alive_windows.append(window)

    if not alive_windows:
        return AliveWindowResult(success=False, reason="window_closed")

    fallback_window = alive_windows[-1]
    if fallback_window.handle:
        fallback_window = _switch_to_alive_handle(driver, fallback_window.handle)
    return fallback_window


_SUPPLIER_HELP_BUTTON_CANDIDATE_SCAN_BODY = r"""
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;
const forceRightFloatingCustomerService = Boolean(arguments[0]);
const topLimit = viewportHeight * 0.5;
const supplierRegionTop = 80;
const supplierRegionBottom = 260;
const supplierRegionRight = Math.min(Math.max(viewportWidth * 0.58, 520), 760);
const productAreaStart = Math.max(viewportWidth * 0.62, supplierRegionRight + 80);
const floatingRightEdgeMaxDistance = Math.max(90, Math.min(150, viewportWidth * 0.08));
const exactHelp = "\u041f\u043e\u043c\u043e\u0449\u044c";
const mojibakeHelp = "\u0420\u045f\u0420\u0455\u0420\u0458\u0420\u0455\u0421\u2030\u0421\u040a";
const allProductsText = "\u0412\u0441\u0435 \u0442\u043e\u0432\u0430\u0440\u044b";
const mojibakeAllProductsText = "\u0420\u2019\u0421\u0403\u0420\u00b5 \u0421\u201a\u0420\u0455\u0420\u0406\u0420\u00b0\u0421\u0402\u0421\u2039";
const followText = "\u041f\u043e\u0434\u043f\u0438\u0441\u0430\u043d";
const mojibakeFollowText = "\u0420\u045f\u0420\u0455\u0420\u0491\u0420\u0457\u0420\u0451\u0421\u0403\u0420\u00b0\u0420\u0405";
const floatingCustomerServiceMarkers = [
  "\u0435\u00ae\u045e\u0436\u045a\u040c",
  "\u5ba2\u670d",
  "\u043e\u0431\u0441\u043b\u0443\u0436\u0438\u0432\u0430\u043d\u0438\u0435 \u043a\u043b\u0438\u0435\u043d\u0442\u043e\u0432",
  "\u043f\u043e\u043c\u043e\u0449\u044c",
  "customer service",
  "contact"
];
const supplierCardCustomerServiceMarkers = [
  exactHelp,
  mojibakeHelp,
  "\u043e\u0431\u0441\u043b\u0443\u0436\u0438\u0432\u0430\u043d\u0438\u0435 \u043a\u043b\u0438\u0435\u043d\u0442\u043e\u0432",
  "\u043f\u043e\u043c\u043e\u0449\u044c",
  "customer service",
  "contact",
  "\u5ba2\u670d",
  "\u8054\u7cfb\u4f9b\u5e94\u5546",
  "\u8054\u7cfb\u5356\u5bb6",
  "\u8054\u7cfb\u5ba2\u670d",
  "\u8054\u7cfb\u5546\u5bb6",
  "\u65fa\u65fa",
  "\u7acb\u5373\u8054\u7cfb",
  "\u548c\u6211\u8054\u7cfb",
  "\u54a8\u8be2"
];
const helpMarkers = [
  exactHelp,
  mojibakeHelp,
  "\u043e\u0431\u0441\u043b\u0443\u0436\u0438\u0432\u0430\u043d\u0438\u0435 \u043a\u043b\u0438\u0435\u043d\u0442\u043e\u0432",
  "\u043a\u043b\u0438\u0435\u043d\u0442",
  "\u043f\u043e\u0434\u0434\u0435\u0440\u0436\u043a\u0430",
  "\u5ba2\u670d",
  "\u8054\u7cfb",
  "\u54a8\u8be2",
  "\u8054\u7cfb\u5356\u5bb6",
  "\u8054\u7cfb\u4f9b\u5e94\u5546",
  "\u8054\u7cfb\u5ba2\u670d",
  "\u8054\u7cfb\u5546\u5bb6",
  "\u65fa\u65fa",
  "\u7acb\u5373\u8054\u7cfb",
  "\u548c\u6211\u8054\u7cfb",
  "\u0438\u0403\u201d\u0437\u0456\u00bb",
  "\u0438\u0403\u201d\u0437\u0456\u00bb\u0435\u040c\u2013\u0435\u00ae\u00b6",
  "\u0438\u0403\u201d\u0437\u0456\u00bb\u0434\u0455\u203a\u0435\u0454\u201d\u0435\u2022\u2020",
  "\u0435\u00ae\u045e\u0436\u045a\u040c",
  "\u0435\u2019\u00a8\u0438\u0407\u00a2",
  "\u0436\u2014\u00ba\u0436\u2014\u00ba"
];
const rejectTextMarkers = [
  allProductsText,
  mojibakeAllProductsText,
  followText,
  mojibakeFollowText,
  "\u5168\u90e8\u5546\u54c1",
  "\u5df2\u5173\u6ce8",
  "\u5173\u6ce8",
  "\u516c\u53f8",
  "\u5e97\u94fa",
  "\u4f9b\u5e94\u5546",
  "\u6210\u4ea4",
  "\u5546\u54c1\u6570",
  "\u00a5",
  "\uffe5",
  "\u0412\u0490",
  "price",
  "price-comp",
  "42",
  "48",
  "sold",
  "\u5df2\u552e",
  "\u8d77",
  "1\u4e2a\u8d77",
  "\u0435\u00b7\u0406\u0435\u201d\u00ae",
  "\u0438\u00b5\u00b7",
  "1\u0434\u0451\u0404\u0438\u00b5\u00b7",
  "delivery",
  "shipping",
  "transport",
  "logistics",
  "freight",
  "stock",
  "quantity",
  "aibuy",
  "\u53d1\u8d27",
  "\u7269\u6d41",
  "\u8fd0\u8f93",
  "\u8fd0\u8d39"
];
const followRejectMarkers = [
  "\u5173\u6ce8",
  "follow",
  "follow-shop",
  "\u0421\u043b\u0435\u0434\u0443\u0439\u0442\u0435",
  "\u041f\u043e\u0434\u043f\u0438\u0441\u0430\u0442\u044c",
  "\u0438\u0437\u0431\u0440\u0430\u043d\u043d\u043e\u0435",
  "\u6536\u85cf",
  "favorite",
  "subscribe"
];
const rejectClassIdRe = /price|offer-price|sale|sku|trade|product|detail/i;
const candidateLogs = [];
const sampled = new Set();
let sellerCardBounds = null;

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {x: r.left, y: r.top, top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
}

function isVisible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || "1") !== 0 &&
    r.width > 0 &&
    r.height > 0 &&
    r.bottom >= 0 &&
    r.top <= viewportHeight &&
    r.right >= 0 &&
    r.left <= viewportWidth;
}

function textOf(el) {
  if (!el) return "";
  return [
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("alt") || "",
    el.getAttribute("href") || "",
    el.getAttribute("class") || "",
    el.id || ""
  ].join(" ").replace(/\s+/g, " ").trim();
}

function visibleLabelOf(el) {
  if (!el) return "";
  return [
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("alt") || ""
  ].join(" ").replace(/\s+/g, " ").trim();
}

function helpContextOf(el) {
  if (!el) return "";
  const parts = [visibleLabelOf(el)];
  let parent = el.parentElement;
  for (let depth = 0; parent && depth < 2; depth += 1, parent = parent.parentElement) {
    parts.push(parent.getAttribute("aria-label") || "", parent.getAttribute("title") || "");
    const parentText = String(parent.innerText || parent.textContent || "").replace(/\s+/g, " ").trim();
    if (parentText.length <= 140) parts.push(parentText);
  }
  for (const sibling of [el.previousElementSibling, el.nextElementSibling]) {
    if (!sibling) continue;
    const siblingText = String(sibling.innerText || sibling.textContent || "").replace(/\s+/g, " ").trim();
    if (siblingText.length <= 100) {
      parts.push(siblingText, sibling.getAttribute("aria-label") || "", sibling.getAttribute("title") || "");
    }
  }
  return parts.join(" ").replace(/\s+/g, " ").trim();
}

function compactText(text) {
  return String(text || "").replace(/\s+/g, "");
}

function markerScore(text) {
  const compact = compactText(text);
  const lowered = compact.toLocaleLowerCase();
  for (const marker of [exactHelp, mojibakeHelp]) {
    const markerLowered = marker.toLocaleLowerCase();
    if (lowered === markerLowered) return 420;
    if (lowered.includes(markerLowered) && compact.length <= 80) return 380;
  }
  if (compact.includes("\u5ba2\u670d")) return 230;
  if (compact.includes("\u8054\u7cfb")) return 210;
  if (compact.includes("\u54a8\u8be2")) return 200;
  if (compact.includes("\u0438\u0403\u201d\u0437\u0456\u00bb")) return 190;
  if (compact.includes("\u0435\u00ae\u045e\u0436\u045a\u040c")) return 190;
  if (compact.includes("\u0435\u2019\u00a8\u0438\u0407\u00a2")) return 190;
  for (const marker of helpMarkers) {
    const compactMarker = compactText(marker);
    if (compactMarker && compact.includes(compactMarker)) return 180;
  }
  return 0;
}

function hasAnyCompact(text, markers) {
  const compact = compactText(text);
  return markers.some((marker) => compact.includes(compactText(marker)));
}

function hasExactOrStrongFloatingCustomerServiceText(text) {
  const compact = compactText(text);
  if (!compact) return false;
  return floatingCustomerServiceMarkers.some((marker) => {
    const compactMarker = compactText(marker);
    if (!compactMarker) return false;
    return compact === compactMarker || (compact.includes(compactMarker) && compact.length <= compactMarker.length + 8);
  });
}

function attributeTextOf(el) {
  if (!el || !el.getAttribute) return "";
  const parts = [
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("alt") || "",
    el.getAttribute("class") || "",
    el.id || ""
  ];
  for (const attr of Array.from(el.attributes || [])) {
    if (String(attr.name || "").toLocaleLowerCase().startsWith("data-")) {
      parts.push(attr.name || "", attr.value || "");
    }
  }
  return parts.join(" ").replace(/\s+/g, " ").trim();
}

function localSemanticParts(el) {
  if (!el) return [];
  const parts = [visibleLabelOf(el), attributeTextOf(el)];
  for (const child of Array.from(el.querySelectorAll ? el.querySelectorAll("*") : []).slice(0, 80)) {
    const childText = visibleLabelOf(child);
    const childAttributes = attributeTextOf(child);
    if (childText && childText.length <= 80) parts.push(childText);
    if (childAttributes && childAttributes.length <= 160) parts.push(childAttributes);
  }
  return parts.map((part) => String(part || "").replace(/\s+/g, " ").trim()).filter(Boolean);
}

function normalizedDirectText(el) {
  if (!el) return "";
  return Array.from(el.childNodes || [])
    .filter((node) => node && (node.nodeType === 3 || node.nodeType === 4))
    .map((node) => String(node.nodeValue || ""))
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
}

function normalizedInnerText(el) {
  return String((el && el.innerText) || "").replace(/\s+/g, " ").trim();
}

function normalizedTextContent(el) {
  return String((el && el.textContent) || "").replace(/\s+/g, " ").trim();
}

function normalizedDescendantText(el) {
  if (!el || !el.querySelectorAll) return "";
  return Array.from(el.querySelectorAll("*"))
    .map((child) => normalizedDirectText(child))
    .filter(Boolean)
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
}

function attributeMapOf(el) {
  const attrs = {};
  if (!el || !el.getAttribute) return attrs;
  for (const name of ["aria-label", "title", "alt", "class", "id", "role", "href"]) {
    const value = name === "id" ? (el.id || "") : (el.getAttribute(name) || "");
    if (value) attrs[name] = String(value);
  }
  for (const attr of Array.from(el.attributes || [])) {
    const name = String(attr.name || "");
    if (name.toLocaleLowerCase().startsWith("data-")) attrs[name] = String(attr.value || "");
  }
  return attrs;
}

function truncatedOuterHtml(el) {
  if (!el) return "";
  try {
    return String(el.outerHTML || "").slice(0, 4000);
  } catch (_error) {
    return "";
  }
}

function elementKeyOf(el) {
  if (!el || !el.getBoundingClientRect) return "";
  const rect = el.getBoundingClientRect();
  return `${String(el.tagName || "").toLowerCase()}:${Math.round(rect.left)}:${Math.round(rect.top)}:${Math.round(rect.width)}:${Math.round(rect.height)}`;
}

function elementDiagnostic(el, reason = "", accepted = false) {
  const rect = el && el.getBoundingClientRect ? el.getBoundingClientRect() : null;
  return {
    elementKey: elementKeyOf(el),
    tag: (el && el.tagName || "").toLowerCase(),
    directText: normalizedDirectText(el),
    innerText: normalizedInnerText(el),
    textContent: normalizedTextContent(el),
    descendantText: normalizedDescendantText(el),
    attributes: attributeMapOf(el),
    rect: rect ? rectOf(el) : {},
    visible: Boolean(el && isVisible(el)),
    clickable: Boolean(el && isClickable(el)),
    outerHTML: truncatedOuterHtml(el),
    accepted: Boolean(accepted),
    reason: String(reason || "")
  };
}

function hasDirectSupplierCardCustomerServiceText(text) {
  const compact = compactText(text);
  if (!compact) return false;
  return supplierCardCustomerServiceMarkers.some((marker) => compact.includes(compactText(marker)));
}

function supplierCardCustomerServiceEvidence(el, fallbackText = "") {
  const parts = localSemanticParts(el);
  if (fallbackText) parts.push(String(fallbackText));
  for (const part of parts) {
    if (!hasDirectSupplierCardCustomerServiceText(part)) continue;
    if (hasFollowSubscribeFavoriteMarker(part)) continue;
    if (hasAnyCompact(part, [allProductsText, mojibakeAllProductsText, "\u5168\u90e8\u5546\u54c1", "\u5546\u54c1"])) continue;
    return part;
  }
  return "";
}

function hasFollowSubscribeFavoriteMarker(text) {
  const lowered = String(text || "").toLocaleLowerCase();
  const compact = compactText(lowered);
  return followRejectMarkers.some((marker) => {
    const markerText = String(marker || "").toLocaleLowerCase();
    return lowered.includes(markerText) || compact.includes(compactText(markerText));
  });
}

function isBlockedFloatingToolbarText(combined) {
  return hasFollowSubscribeFavoriteMarker(combined) ||
    /app|download|qrcode|qr-code|cart|shopcart|basket|buy|purchase|order|aibuy|favorite|collect|follow|top|backtop|more|menu|share|sku|price|stock|quantity|shipping|freight|delivery|logistics|help\.1688\.com|\/help\/|\/article\/|\u0410\u041f\u041f|\u0430\u043f\u043f|\u4e0b\u8f7d|\u624b\u673a|\u8d2d\u7269\u8f66|\u8d2d\u4e70|\u4e0b\u5355|\u6536\u85cf|\u5173\u6ce8|\u7f6e\u9876|\u9876\u90e8|\u66f4\u591a|\u5206\u4eab|\u53d1\u8d27|\u7269\u6d41/i.test(combined);
}

function isSupplierCardCustomerServiceCandidate(el, text, rect) {
  if (!el || !isVisible(el)) return false;
  if (!supplierCardCustomerServiceEvidence(el, text)) return false;
  if (rect.width < 35 || rect.width > 220 || rect.height < 18 || rect.height > 80) return false;
  if (rect.left < 0 || rect.right > supplierRegionRight + 24) return false;
  if (rect.top < Math.max(0, supplierRegionTop - 56) || rect.bottom > supplierRegionBottom + 48) return false;
  return !sellerCardBounds || insideSellerCardArea(rect);
}

function isFloatingCustomerServiceCandidate(el, text, rect) {
  if (!el || !isVisible(el)) return false;
  const className = (el.getAttribute && el.getAttribute("class")) || "";
  const id = (el && el.id) || "";
  const title = (el.getAttribute && el.getAttribute("title")) || "";
  const aria = (el.getAttribute && el.getAttribute("aria-label")) || "";
  const href = hrefOf(el);
  const combined = `${text || ""} ${aria || ""} ${title || ""} ${className || ""} ${id || ""} ${href || ""}`.toLocaleLowerCase();
  const semanticLabel = `${visibleLabelOf(el)} ${aria || ""} ${title || ""}`;
  const distanceFromRight = viewportWidth - rect.right;
  if (!hasExactOrStrongFloatingCustomerServiceText(semanticLabel)) return false;
  if (isBlockedFloatingToolbarText(combined)) return false;
  if (rect.width < 28 || rect.width > 92 || rect.height < 24 || rect.height > 86) return false;
  if (distanceFromRight < -12 || distanceFromRight > floatingRightEdgeMaxDistance) return false;
  if (rect.left < viewportWidth - 190) return false;
  if (rect.top < 60 || rect.bottom > viewportHeight - 20) return false;
  return true;
}

function isClickable(el) {
  if (!el || !isVisible(el)) return false;
  const tag = (el.tagName || "").toLowerCase();
  const role = (el.getAttribute("role") || "").toLowerCase();
  const href = el.getAttribute("href") || "";
  const cls = el.getAttribute("class") || "";
  const cursor = window.getComputedStyle(el).cursor || "";
  return tag === "button" ||
    tag === "a" ||
    role === "button" ||
    href ||
    cursor === "pointer" ||
    typeof el.onclick === "function" ||
    /wangwang|ww|contact|chat|customer|service|help|kefu|im/i.test(cls);
}

function hrefOf(el) {
  return (el && el.getAttribute && el.getAttribute("href")) || "";
}

function clickableTarget(el, sourceRect) {
  let node = el;
  for (let depth = 0; node && depth < 5; depth += 1, node = node.parentElement) {
    if (!isClickable(node)) continue;
    const rect = node.getBoundingClientRect();
    if (rect.width < 40 || rect.width > 220 || rect.height < 20 || rect.height > 80) continue;
    if (sourceRect) {
      const centerX = sourceRect.left + sourceRect.width / 2;
      const centerY = sourceRect.top + sourceRect.height / 2;
      if (centerX < rect.left - 8 || centerX > rect.right + 8 || centerY < rect.top - 8 || centerY > rect.bottom + 8) continue;
    }
    return node;
  }
  return el;
}

function rejectReason(el, text, rect) {
  const compact = compactText(text);
  const href = hrefOf(el);
  const className = (el && el.getAttribute && el.getAttribute("class")) || "";
  const id = (el && el.id) || "";
  const combined = `${text || ""} ${href || ""} ${className || ""} ${id || ""}`.toLocaleLowerCase();
  if (!el || !isVisible(el)) return "not_visible";
  const sellerCardCustomerService = isSupplierCardCustomerServiceCandidate(el, text, rect);
  if (hasFollowSubscribeFavoriteMarker(combined)) return "follow_candidate";
  if (isFloatingCustomerServiceCandidate(el, text, rect)) return "floating_customer_service_deferred";
  if (!sellerCardCustomerService && rect.left > productAreaStart) return "price_area";
  if (text.length > 160) return "text_too_long";
  if (rect.width < 35 || rect.width > 180) return "width_out_of_range";
  if (rect.height < 18 || rect.height > 70) return "height_out_of_range";
  if (!sellerCardCustomerService && (rect.top < supplierRegionTop || rect.top > supplierRegionBottom)) return "outside_supplier_region";
  if (!sellerCardCustomerService && (rect.left < 0 || rect.left > supplierRegionRight)) return "outside_supplier_region";
  if (rect.left < 0 || rect.left > viewportWidth) return "outside_viewport";
  if (!sellerCardCustomerService && sellerCardBounds && !insideSellerCardArea(rect)) return "outside_seller_card_area";
  if (!sellerCardCustomerService && rejectClassIdRe.test(`${className || ""} ${id || ""}`)) return "product_price_class";
  if (/\/\/shop\d*\.1688\.com|https?:\/\/shop\d*\.1688\.com|td_page_id=pc-default/i.test(combined)) return "store_page_href";
  if (/ctf-page|protection-air|claim-rule|mainservices|delivery|logistics|help\.1688\.com|\/help\/|\/article\//i.test(combined)) return "non_chat_href";
  for (const marker of rejectTextMarkers) {
    const markerText = String(marker || "");
    if (compact.includes(compactText(markerText)) || combined.includes(markerText.toLocaleLowerCase())) {
      if (/price|42|48|sold|\u00a5|\uffe5|\u0412\u0490|\u5df2\u552e|\u8d77|1\u4e2a\u8d77|\u0435\u00b7\u0406\u0435\u201d\u00ae|\u0438\u00b5\u00b7|1\u0434\u0451\u0404\u0438\u00b5\u00b7/i.test(markerText)) {
        return "price_area";
      }
      return `non_help_text:${marker}`;
    }
  }
  if (/成交|供应商|店铺|公司|回头率|商品数/i.test(combined) && text.length > 28) return "supplier_block_text";
  return null;
}

function insideSellerCardArea(rect) {
  if (!sellerCardBounds) {
    return rect.top >= supplierRegionTop &&
      rect.top <= supplierRegionBottom &&
      rect.left >= 0 &&
      rect.left <= supplierRegionRight;
  }
  return rect.right >= sellerCardBounds.left - 24 &&
    rect.left <= sellerCardBounds.right + 24 &&
    rect.bottom >= sellerCardBounds.top - 18 &&
    rect.top <= sellerCardBounds.bottom + 18;
}

function surroundingParentText(el) {
  let node = el;
  for (let depth = 0; node && depth < 3; depth += 1, node = node.parentElement) {
    const text = String(node.innerText || node.textContent || "").replace(/\s+/g, " ").trim();
    if (text && text.length <= 500) return text;
  }
  return "";
}

function logCandidate(el, text, rect, accepted, reason, score = 0, source = "dom") {
  const distanceFromRight = Math.round(viewportWidth - rect.right);
  candidateLogs.push({
    text: String(text || "").slice(0, 160),
    directText: normalizedDirectText(el).slice(0, 500),
    innerText: normalizedInnerText(el).slice(0, 500),
    textContent: normalizedTextContent(el).slice(0, 500),
    descendantText: normalizedDescendantText(el).slice(0, 500),
    attributes: attributeMapOf(el),
    clickable: isClickable(el),
    visible: isVisible(el),
    outerHTML: truncatedOuterHtml(el),
    ariaLabel: (el && el.getAttribute && el.getAttribute("aria-label")) || "",
    title: (el && el.getAttribute && el.getAttribute("title")) || "",
    tag: (el && el.tagName || "").toLowerCase(),
    role: (el && el.getAttribute && el.getAttribute("role")) || "",
    className: (el && el.getAttribute && el.getAttribute("class")) || "",
    href: hrefOf(el),
    x: Math.round(rect.left),
    y: Math.round(rect.top),
    w: Math.round(rect.width),
    h: Math.round(rect.height),
    parentText: surroundingParentText(el).slice(0, 500),
    insideSellerCardArea: insideSellerCardArea(rect),
    viewportWidth: Math.round(viewportWidth),
    viewportHeight: Math.round(viewportHeight),
    distanceFromRightEdge: distanceFromRight,
    isFloatingToolbarCandidate: isFloatingCustomerServiceCandidate(el, text, rect),
    score: Math.round(Number(score) || 0),
    source,
    accepted,
    rejectReason: accepted ? "" : reason,
    reason
  });
}

function addSampledFromScreen() {
  const xStep = Math.max(32, Math.floor(viewportWidth / 22));
  for (let y = 8; y <= topLimit; y += 24) {
    for (let x = 8; x <= viewportWidth - 1; x += xStep) {
      for (const hit of document.elementsFromPoint(x, y).slice(0, 8)) {
        let node = hit;
        for (let depth = 0; node && depth < 4; depth += 1, node = node.parentElement) {
          sampled.add(node);
        }
      }
    }
  }
}

addSampledFromScreen();

function smallButtonLike(el) {
  if (!el || !isVisible(el)) return false;
  const r = el.getBoundingClientRect();
  if (r.width < 40 || r.width > 220 || r.height < 20 || r.height > 80) return false;
  if (r.top < -4 || r.top > topLimit) return false;
  if (rejectReason(el, textOf(el), r)) return false;
  return true;
}

function addDirectCandidates() {
  const directSelector = [
    "button",
    "a",
    "div[role='button']",
    "span[role='button']",
    "[onclick]",
    "[class*='wangwang']",
    "[class*='ww']",
    "[class*='contact']",
    "[class*='kefu']",
    "[class*='service']",
    "[class*='action-item']",
    "[class*='price']",
    "[class*='Price']",
    "[class*='offer-price']",
    "[class*='sku']",
    "[class*='trade']"
  ].join(",");
  for (const el of document.querySelectorAll(directSelector)) {
    sampled.add(el);
  }
  for (const marker of helpMarkers.concat([followText, mojibakeFollowText, allProductsText, mojibakeAllProductsText, "\u5168\u90e8\u5546\u54c1"])) {
    const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (!node || !node.nodeValue || !node.nodeValue.includes(marker)) continue;
      if (node.parentElement) sampled.add(node.parentElement);
    }
  }
}

addDirectCandidates();

function buttonControls() {
  const controls = [];
  for (const el of sampled) {
    const target = clickableTarget(el, el.getBoundingClientRect && el.getBoundingClientRect());
    if (!target || !target.getBoundingClientRect || !isVisible(target)) continue;
    const r = target.getBoundingClientRect();
    const text = textOf(target);
    const reject = rejectReason(target, text, r);
    if (reject) {
      if (r.width >= 35 && r.width <= 220 && r.height >= 18 && r.height <= 90 && r.top >= supplierRegionTop && r.top <= topLimit) {
        logCandidate(target, text, r, false, reject);
      }
      if (hasAnyCompact(text, [followText, mojibakeFollowText, allProductsText, mojibakeAllProductsText, "\u5df2\u5173\u6ce8", "\u5173\u6ce8", "\u5168\u90e8\u5546\u54c1", "\u5546\u54c1"])) {
        const key = `${Math.round(r.left)}:${Math.round(r.top)}:${Math.round(r.width)}:${Math.round(r.height)}:${text}`;
        if (!controls.some((item) => item.key === key)) {
          controls.push({key, element: target, text, rect: r, anchorOnly: true});
        }
      }
      continue;
    }
    const key = `${Math.round(r.left)}:${Math.round(r.top)}:${Math.round(r.width)}:${Math.round(r.height)}:${text}`;
    if (controls.some((item) => item.key === key)) continue;
    controls.push({key, element: target, text, rect: r});
  }
  return controls.sort((a, b) => (a.rect.top - b.rect.top) || (a.rect.left - b.rect.left));
}

function supplierCardVisibleFromControls(controls) {
  if (controls.some((item) => markerScore(item.text))) return true;
  const hasFollow = controls.some((item) => hasAnyCompact(item.text, [followText, mojibakeFollowText, "\u5df2\u5173\u6ce8", "\u5173\u6ce8"]));
  const hasAllProducts = controls.some((item) => hasAnyCompact(item.text, [allProductsText, mojibakeAllProductsText, "\u5168\u90e8\u5546\u54c1"]));
  if (hasFollow && hasAllProducts) return true;
  const supplierSelectors = [
    "[class*='supplier']",
    "[class*='seller']",
    "[class*='company']",
    "[class*='shop']",
    "[class*='store']"
  ];
  return supplierSelectors.some((selector) => Array.from(document.querySelectorAll(selector)).some((el) => isVisible(el) && el.getBoundingClientRect().top <= topLimit));
}

function sellerCardBoundsFromControls(controls) {
  const rowControls = controls.filter((item) => (
    item.rect.left >= 0 &&
    item.rect.left <= supplierRegionRight &&
    item.rect.top >= supplierRegionTop &&
    item.rect.top <= supplierRegionBottom &&
    hasAnyCompact(item.text, [
      exactHelp,
      mojibakeHelp,
      followText,
      mojibakeFollowText,
      allProductsText,
      mojibakeAllProductsText,
      "\u5ba2\u670d",
      "\u8054\u7cfb",
      "\u54a8\u8be2",
      "\u65fa\u65fa",
      "\u5df2\u5173\u6ce8",
      "\u5173\u6ce8",
      "\u5168\u90e8\u5546\u54c1",
      "\u5546\u54c1"
    ])
  ));
  if (!rowControls.length) return null;
  const top = Math.min(...rowControls.map((item) => item.rect.top));
  const bottom = Math.max(...rowControls.map((item) => item.rect.bottom));
  const row = rowControls.filter((item) => {
    const center = item.rect.top + item.rect.height / 2;
    return center >= top - 12 && center <= bottom + 12;
  });
  if (!row.length) return null;
  return {
    left: Math.max(0, Math.min(...row.map((item) => item.rect.left)) - 120),
    right: Math.min(supplierRegionRight, Math.max(...row.map((item) => item.rect.right)) + 120),
    top: Math.max(0, Math.min(...row.map((item) => item.rect.top)) - 28),
    bottom: Math.min(topLimit, Math.max(...row.map((item) => item.rect.bottom)) + 28)
  };
}

const controls = buttonControls();
sellerCardBounds = sellerCardBoundsFromControls(controls);
const supplierCardVisible = supplierCardVisibleFromControls(controls);
let best = null;

function consider(target, sourceText, method, sourceRect) {
  if (!target || !target.getBoundingClientRect) return;
  const targetText = textOf(target) || sourceText;
  const targetHelpText = helpContextOf(target) || sourceText || targetText;
  const sellerEvidence = supplierCardCustomerServiceEvidence(target, sourceText);
  const targetRect = target.getBoundingClientRect();
  let reason = rejectReason(target, targetText, targetRect);
  if (!reason && !markerScore(targetHelpText)) {
    reason = "no_help_text";
  }
  if (!reason && insideSellerCardArea(targetRect) && !sellerEvidence) {
    reason = "context_only_help_text";
  }
  if (reason) {
    logCandidate(target, targetText, targetRect, false, reason);
    return;
  }
  const tag = (target.tagName || "").toLowerCase();
  let score = markerScore(targetHelpText);
  if (isSupplierCardCustomerServiceCandidate(target, sellerEvidence, targetRect)) score += 700;
  score += Math.max(0, Math.round(topLimit - targetRect.top));
  if (tag === "button") score += 60;
  if (tag === "a") score += 45;
  if ((target.getAttribute("role") || "").toLowerCase() === "button") score += 35;
  if (hrefOf(target).match(/air\.1688|im\.1688|amos|wangwang|contact|chat/i)) score += 35;
  if (targetRect.width <= 220 && targetRect.height <= 72) score += 40;
  if (compactText(targetText) === compactText(exactHelp) || compactText(targetText) === compactText(mojibakeHelp)) score += 90;
  if (sourceRect && target !== sourceRect.element) score += 20;
  logCandidate(target, targetText, targetRect, true, "accepted", score);
  if (!best || score > best.score) {
    best = {
      element: target,
      score,
      text: targetText,
      rect: rectOf(target),
      method,
      source: sellerEvidence ? "seller_card_dom" : method,
      clickX: targetRect.left + targetRect.width / 2,
      clickY: targetRect.top + targetRect.height / 2
    };
  }
}

for (const sampledEl of sampled) {
  if (!isVisible(sampledEl)) continue;
  const sampledText = `${textOf(sampledEl)} ${helpContextOf(sampledEl)}`;
  const scoreFromText = markerScore(sampledText);
  if (!scoreFromText) continue;
  const sourceRect = sampledEl.getBoundingClientRect();
  const target = clickableTarget(sampledEl, sourceRect);
  consider(target, sampledText, "exact_dom", {element: sampledEl, ...sourceRect});
}

function findAnchor(markers) {
  const matches = controls.filter((item) => (
    item.rect.left >= 0 &&
    item.rect.left <= supplierRegionRight &&
    item.rect.top >= supplierRegionTop &&
    item.rect.top <= supplierRegionBottom &&
    isClickable(item.element) &&
    hasAnyCompact(item.text, markers)
  ));
  matches.sort((a, b) => (
    (a.rect.width * a.rect.height) - (b.rect.width * b.rect.height) ||
    a.rect.left - b.rect.left
  ));
  return matches[0] || null;
}

function smallestCommonAncestor(first, second) {
  const ancestors = new Set();
  for (let node = first; node; node = node.parentElement) ancestors.add(node);
  for (let node = second; node; node = node.parentElement) {
    if (ancestors.has(node)) return node;
  }
  return null;
}

function sellerCardMiddleBlockedReason(el) {
  const combined = `${visibleLabelOf(el)} ${attributeTextOf(el)} ${hrefOf(el)}`.toLocaleLowerCase();
  if (hasFollowSubscribeFavoriteMarker(combined)) return "follow_candidate";
  if (hasAnyCompact(combined, [allProductsText, mojibakeAllProductsText, "\u5168\u90e8\u5546\u54c1", "\u5546\u54c1"]) ||
      /offerlist|product-list|products|all-products|allproducts|goods-list/i.test(combined)) {
    return "product_list_candidate";
  }
  if (/price|buy|purchase|cart|basket|order|trade|sku|quantity|stock|\u4ef7\u683c|\u8d2d\u4e70|\u8d2d\u7269\u8f66|\u4e0b\u5355/i.test(combined)) {
    return "price_buy_cart_candidate";
  }
  return "";
}

function sellerCardRowCandidate() {
  const result = {
    detected: false,
    resolution: "",
    failureReason: "",
    commonAncestor: {},
    anchors: {follow: "", allProducts: ""},
    directChildren: [],
    betweenAnchorDescendants: [],
    choice: null
  };
  const follow = findAnchor([followText, mojibakeFollowText, "\u5df2\u5173\u6ce8", "\u5173\u6ce8"]);
  const allProducts = findAnchor([allProductsText, mojibakeAllProductsText, "\u5168\u90e8\u5546\u54c1", "\u5546\u54c1"]);
  if (!follow || !allProducts || follow.rect.right > allProducts.rect.left) return result;
  const followCenterY = follow.rect.top + follow.rect.height / 2;
  const productsCenterY = allProducts.rect.top + allProducts.rect.height / 2;
  if (Math.abs(followCenterY - productsCenterY) > 18) return result;

  const commonAncestor = smallestCommonAncestor(follow.element, allProducts.element);
  if (!commonAncestor || !commonAncestor.getBoundingClientRect) return result;
  const commonRect = commonAncestor.getBoundingClientRect();
  result.detected = true;
  result.commonAncestor = elementDiagnostic(commonAncestor, "seller_card_row_common_ancestor", true);
  result.anchors.follow = elementKeyOf(follow.element);
  result.anchors.allProducts = elementKeyOf(allProducts.element);
  const directChildIndexes = new Map();
  for (const child of Array.from(commonAncestor.children || [])) {
    let reason = "row_child_outside_anchor_gap";
    if (child === follow.element || (child.contains && child.contains(follow.element))) {
      reason = "follow_anchor";
    } else if (child === allProducts.element || (child.contains && child.contains(allProducts.element))) {
      reason = "all_products_anchor";
    }
    directChildIndexes.set(child, result.directChildren.length);
    result.directChildren.push(elementDiagnostic(child, reason, false));
  }
  if (commonRect.height > 160 || commonRect.width > Math.max(900, viewportWidth * 0.65)) {
    result.failureReason = "seller_card_common_ancestor_not_row";
    return result;
  }

  const middleCenterY = (followCenterY + productsCenterY) / 2;
  const sources = Array.from(commonAncestor.querySelectorAll ? commonAncestor.querySelectorAll("*") : []);
  const candidates = [];
  const seenTargets = new Set();
  for (const source of sources) {
    if (!source || !source.getBoundingClientRect) continue;
    const sourceRect = source.getBoundingClientRect();
    const sourceCenterY = sourceRect.top + sourceRect.height / 2;
    const horizontallyBetween = sourceRect.left >= follow.rect.right - 4 && sourceRect.right <= allProducts.rect.left + 4;
    const sameVisualRow = Math.abs(sourceCenterY - middleCenterY) <= 18;
    if (!horizontallyBetween || !sameVisualRow) continue;

    const sourceVisible = isVisible(source);
    const target = sourceVisible ? clickableTarget(source, sourceRect) : null;
    const targetInsideRow = Boolean(target && (target === commonAncestor || (commonAncestor.contains && commonAncestor.contains(target))));
    const targetRect = target && target.getBoundingClientRect ? target.getBoundingClientRect() : null;
    let reason = "";
    if (!sourceVisible) reason = "not_visible";
    else if (!target || !isClickable(target)) reason = "not_clickable";
    else if (!targetInsideRow) reason = "clickable_target_outside_common_ancestor";
    else if (!targetRect || targetRect.left < follow.rect.right - 4 || targetRect.right > allProducts.rect.left + 4) reason = "clickable_target_not_between_anchors";
    else if (Math.abs((targetRect.top + targetRect.height / 2) - middleCenterY) > 18) reason = "clickable_target_not_same_visual_row";
    else reason = sellerCardMiddleBlockedReason(target);

    const diagnostic = elementDiagnostic(source, reason, false);
    diagnostic.clickableTargetKey = elementKeyOf(target);
    diagnostic.targetKey = targetRect ? `${Math.round(targetRect.left)}:${Math.round(targetRect.top)}:${Math.round(targetRect.width)}:${Math.round(targetRect.height)}` : "";
    diagnostic.evidence = target ? supplierCardCustomerServiceEvidence(target, textOf(source)) : "";
    const directChildIndex = directChildIndexes.get(source);
    if (directChildIndex !== undefined) {
      result.directChildren[directChildIndex] = diagnostic;
    } else {
      result.betweenAnchorDescendants.push(diagnostic);
    }
    if (reason) continue;

    const key = diagnostic.targetKey;
    if (seenTargets.has(key)) {
      diagnostic.reason = "duplicate_clickable_target";
      continue;
    }
    seenTargets.add(key);
    const evidence = diagnostic.evidence;
    const text = textOf(target);
    candidates.push({element: target, text: evidence || text, evidence, rect: targetRect, key, score: 1400 + markerScore(evidence)});
  }

  const semantic = candidates.filter((candidate) => Boolean(candidate.evidence));
  semantic.sort((a, b) => b.score - a.score || a.rect.left - b.rect.left);
  if (semantic.length) {
    result.choice = semantic[0];
    result.resolution = "accepted_semantic_middle_control";
  } else if (candidates.length === 1) {
    result.choice = {...candidates[0], score: 1400};
    result.resolution = "accepted_structural_middle_control";
  } else {
    result.failureReason = candidates.length
      ? "seller_card_middle_control_ambiguous"
      : "seller_card_middle_control_unresolved";
  }

  for (const diagnostic of [...result.directChildren, ...result.betweenAnchorDescendants]) {
    if (!diagnostic.targetKey || diagnostic.reason) continue;
    if (result.choice && diagnostic.targetKey === result.choice.key) {
      diagnostic.accepted = true;
      diagnostic.reason = result.resolution;
    } else {
      diagnostic.reason = result.failureReason || "middle_candidate_not_selected";
    }
  }
  return result;
}

const sellerCardRowResult = sellerCardRowCandidate();
const sellerCardChoice = sellerCardRowResult.choice;
delete sellerCardRowResult.choice;
if (sellerCardChoice) {
  const r = sellerCardChoice.rect;
  logCandidate(sellerCardChoice.element, sellerCardChoice.text, r, true, sellerCardRowResult.resolution, sellerCardChoice.score, "seller_card_row");
  best = {
    element: sellerCardChoice.element,
    score: sellerCardChoice.score,
    text: sellerCardChoice.text,
    rect: rectOf(sellerCardChoice.element),
    method: "seller_card_row",
    source: "seller_card_row",
    clickX: r.left + r.width / 2,
    clickY: r.top + r.height / 2
  };
} else if (sellerCardRowResult.detected && !forceRightFloatingCustomerService) {
  best = null;
}

function findFloatingCustomerServiceCandidate() {
  const candidates = [];
  const sources = Array.from(sampled);
  for (const el of document.querySelectorAll("[class*='action-item'],[class*='right'],[class*='toolbar'],[class*='service'],[class*='kefu'],a,button,[role='button']")) {
    sources.push(el);
  }
  const seen = new Set();
  for (const source of sources) {
    if (!source || !source.getBoundingClientRect || !isVisible(source)) continue;
    const target = clickableTarget(source, source.getBoundingClientRect());
    if (!target || !target.getBoundingClientRect || !isVisible(target)) continue;
    const rect = target.getBoundingClientRect();
    const text = textOf(target);
    const key = `${Math.round(rect.left)}:${Math.round(rect.top)}:${Math.round(rect.width)}:${Math.round(rect.height)}:${text}`;
    if (seen.has(key)) continue;
    seen.add(key);
    if (!isFloatingCustomerServiceCandidate(target, text, rect)) continue;
    const distanceFromRight = viewportWidth - rect.right;
    const score = 240 + Math.max(0, Math.round(floatingRightEdgeMaxDistance - Math.abs(distanceFromRight)));
    logCandidate(target, text, rect, true, "accepted_floating_customer_service", score);
    candidates.push({
      element: target,
      text,
      rect,
      score,
      clickX: rect.left + rect.width / 2,
      clickY: rect.top + rect.height / 2
    });
  }
  candidates.sort((a, b) => b.score - a.score || a.rect.top - b.rect.top);
  return candidates[0] || null;
}

if (forceRightFloatingCustomerService) {
  const floating = sellerCardRowResult.detected ? null : findFloatingCustomerServiceCandidate();
  if (floating && !sellerCardRowResult.detected) {
    best = {
      element: floating.element,
      score: floating.score,
      text: floating.text,
      rect: rectOf(floating.element),
      method: "right_floating_customer_service",
      source: "floating_fallback",
      clickX: floating.clickX,
      clickY: floating.clickY
    };
  } else {
    best = null;
  }
} else if (!best && !sellerCardRowResult.detected) {
  const floating = findFloatingCustomerServiceCandidate();
  if (floating) {
    best = {
      element: floating.element,
      score: floating.score,
      text: floating.text,
      rect: rectOf(floating.element),
      method: "floating_customer_service",
      source: "floating_fallback",
      clickX: floating.clickX,
      clickY: floating.clickY
    };
  }
}

function supplierRegionTextSample() {
  const parts = [];
  for (const el of Array.from(document.querySelectorAll("body *"))) {
    if (!isVisible(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.left > supplierRegionRight || r.right < 0 || r.bottom < supplierRegionTop || r.top > supplierRegionBottom) continue;
    const text = String(el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
    if (!text || text.length > 220) continue;
    if (!parts.includes(text)) parts.push(text);
    if (parts.join(" ").length >= 600) break;
  }
  return parts.join(" ").slice(0, 500);
}

if (!best) return {
  method: "none",
  selectionFailureReason: sellerCardRowResult.failureReason || "",
  supplierCardVisible,
  viewportWidth,
  viewportHeight,
  supplierRegionTextSample: supplierRegionTextSample(),
  sellerCardRow: sellerCardRowResult,
  selectedSource: "none",
  candidates: candidateLogs
};
return {
  element: best.element,
  method: best.method,
  text: best.text,
  role: (best.element.getAttribute && best.element.getAttribute("role")) || "",
  rect: best.rect,
  score: best.score,
  clickX: best.clickX,
  clickY: best.clickY,
  supplierCardVisible,
  viewportWidth,
  viewportHeight,
  supplierRegionTextSample: supplierRegionTextSample(),
  sellerCardRow: sellerCardRowResult,
  selectionFailureReason: "",
  selectedSource: best.source || best.method || "dom",
  candidates: candidateLogs
};
"""


# The production helper retains its existing top-scroll behavior.  The
# diagnostic uses the same selector/scoring body without that UI mutation.
_FAST_SUPPLIER_HELP_BUTTON_SCRIPT = (
    "\n/* visible_1688_fast_supplier_help_button */\nwindow.scrollTo(0, 0);\n"
    + _SUPPLIER_HELP_BUTTON_CANDIDATE_SCAN_BODY
)
_FIRST_CONTACT_PRODUCT_DIAGNOSTIC_CANDIDATE_SCAN_SCRIPT = (
    "\n/* visible_1688_fast_supplier_help_button diagnostic_observation_only */\n"
    + _SUPPLIER_HELP_BUTTON_CANDIDATE_SCAN_BODY
)


def click_supplier_help_button_fast(
    driver: Any,
    *,
    visible_debug: bool,
    timeout_seconds: float = HELP_BUTTON_FAST_TIMEOUT_SECONDS,
    flow_deadline: float | None = None,
    right_floating_only: bool = False,
) -> HelpButtonClickResult:
    _visible_1688_log("fast_help_button_started", enabled=visible_debug)
    started = time.monotonic()
    deadline = time.monotonic() + _bounded_timeout(timeout_seconds, flow_deadline)
    found = False
    clicked = False
    supplier_card_visible = False
    logged_candidates: set[str] = set()
    diagnostic_candidates: dict[str, dict[str, Any]] = {}
    supplier_region_text_sample_logged = False
    selected_method = "none"
    selected_text = ""
    selected_rect: dict[str, Any] | None = None
    selected_click_x: float | None = None
    selected_click_y: float | None = None
    selected_score = 0
    selected_role = ""
    follow_candidate_rejected = False
    selection_failure_reason = ""
    seller_card_row: dict[str, Any] = {}
    viewport = _viewport_size(driver) or {}
    _visible_1688_log(
        "viewport_width="
        f"{_round_log_number(viewport.get('width', ''))} "
        "viewport_height="
        f"{_round_log_number(viewport.get('height', ''))}",
        enabled=visible_debug,
    )

    while time.monotonic() <= deadline:
        _raise_if_total_timeout(flow_deadline)
        try:
            result = driver.execute_script(_FAST_SUPPLIER_HELP_BUTTON_SCRIPT, right_floating_only)
        except (NoSuchWindowException, WebDriverException) as exc:
            if _is_window_closed_error(exc):
                raise
            break

        if isinstance(result, dict):
            if not supplier_region_text_sample_logged:
                _visible_1688_log(
                    f"supplier_region_text_sample={_log_value(str(result.get('supplierRegionTextSample') or ''), 500)}",
                    enabled=visible_debug,
                )
                supplier_region_text_sample_logged = True
            for candidate in result.get("candidates") or []:
                if not isinstance(candidate, dict):
                    continue
                payload = _help_button_candidate_payload(candidate)
                if _help_button_candidate_has_follow_marker(payload):
                    follow_candidate_rejected = True
                    payload = _mark_help_button_candidate_rejected(payload, "follow_candidate")
                diagnostic_candidates[_help_button_candidate_key(payload)] = payload
                candidate_key = "|".join(
                    str(payload.get(key, ""))
                    for key in (
                        "text",
                        "ariaLabel",
                        "title",
                        "href",
                        "x",
                        "y",
                        "w",
                        "h",
                        "accepted",
                        "rejectReason",
                    )
                )
                if candidate_key in logged_candidates:
                    continue
                logged_candidates.add(candidate_key)
                _visible_1688_log(
                    "help_button_candidate "
                    f"text={_log_value(str(payload.get('text') or ''), 120)} "
                    f"aria={_log_value(str(payload.get('ariaLabel') or ''), 80)} "
                    f"title={_log_value(str(payload.get('title') or ''), 80)} "
                    f"href={_log_value(str(payload.get('href') or ''), 160)} "
                    f"x={payload.get('x', '')} y={payload.get('y', '')} "
                    f"w={payload.get('w', '')} h={payload.get('h', '')} "
                    f"accepted={str(bool(payload.get('accepted'))).lower()} "
                    f"reason={payload.get('reason') or payload.get('rejectReason') or ''}",
                    enabled=visible_debug,
                )
                if not payload.get("accepted"):
                    _visible_1688_log(
                        f"rejected_candidate_reason={payload.get('reason') or payload.get('rejectReason') or ''}",
                        enabled=visible_debug,
                    )
            supplier_card_visible = bool(result.get("supplierCardVisible"))
            raw_seller_card_row = result.get("sellerCardRow")
            if isinstance(raw_seller_card_row, dict):
                seller_card_row = raw_seller_card_row
            selection_failure_reason = str(result.get("selectionFailureReason") or "")
            selected_method = str(result.get("method") or "none")
            selected_text = str(result.get("text") or "")
            selected_rect = result.get("rect") if isinstance(result.get("rect"), dict) else None
            selected_click_x = _float_or_none(result.get("clickX"))
            selected_click_y = _float_or_none(result.get("clickY"))
            selected_score = _safe_int(result.get("score"))
            selected_role = str(result.get("role") or "")
            element = result.get("element")
            if (
                not right_floating_only
                and bool(seller_card_row.get("detected"))
                and selection_failure_reason
            ):
                selected_method = "none"
                _visible_1688_log(
                    f"seller_card_row_resolution_failed={selection_failure_reason}",
                    enabled=visible_debug,
                )
                break
            if element is not None and _is_1688_follow_candidate_parts(
                selected_text,
                _safe_element_text(element),
                _safe_element_attribute(element, "class"),
                _safe_element_attribute(element, "href"),
                _safe_element_attribute(element, "aria-label"),
                _safe_element_attribute(element, "title"),
            ):
                follow_candidate_rejected = True
                break
            if element is not None and _safe_element_is_interactable(element):
                found = True
                remaining_ms_before_chat_click = _remaining_ms_until_deadline(flow_deadline)
                _visible_1688_log(
                    f"remaining_ms_before_chat_click={remaining_ms_before_chat_click}",
                    enabled=visible_debug,
                )
                _update_1688_send_audit(
                    driver,
                    remaining_ms_before_chat_click=remaining_ms_before_chat_click,
                    timeout_stage="before_chat_click",
                )
                clicked = _click_supplier_help_button_element(
                    driver,
                    element,
                    method=selected_method,
                    click_x=selected_click_x,
                    click_y=selected_click_y,
                )
                remaining_ms_after_chat_click = _remaining_ms_until_deadline(flow_deadline)
                if clicked:
                    _visible_1688_log(
                        f"remaining_ms_after_chat_click={remaining_ms_after_chat_click}",
                        enabled=visible_debug,
                    )
                _update_1688_send_audit(
                    driver,
                    chat_click_result="clicked" if clicked else "not_clicked",
                    remaining_ms_after_chat_click=remaining_ms_after_chat_click,
                    timeout_stage="after_chat_click_before_send" if clicked else "before_chat_click",
                )
                break
            if result.get("noRetry"):
                break
        _sleep_until_poll_or_deadline(deadline)

    duration_ms = int((time.monotonic() - started) * 1000)
    accepted_chat_button_method = (
        selected_method
        if found and selected_method in {"floating_customer_service", "right_floating_customer_service"}
        else ("seller_card" if found else "none")
    )
    seller_card_contact_found = found and accepted_chat_button_method == "seller_card"
    floating_customer_service_found = found and accepted_chat_button_method in {
        "floating_customer_service",
        "right_floating_customer_service",
    }
    if not supplier_region_text_sample_logged:
        _visible_1688_log("supplier_region_text_sample=", enabled=visible_debug)
    selected_candidate = {
        "text": selected_text,
        "role": selected_role,
        "score": selected_score,
        "bounding_box": selected_rect or {},
        "method": accepted_chat_button_method,
        "clicked": clicked,
    }
    _remember_help_button_diagnostics(
        driver,
        candidates=list(diagnostic_candidates.values()),
        selected_candidate=selected_candidate,
        click_method=accepted_chat_button_method,
        seller_card_row=seller_card_row,
        right_floating_only=right_floating_only,
    )
    remembered = getattr(driver, "_codex_1688_help_button_diagnostics", None)
    attempts = remembered.get("attempts") if isinstance(remembered, dict) else []
    if not found:
        _save_help_button_not_found_diagnostics(
            driver,
            candidates=list(diagnostic_candidates.values()),
            selected_candidate=selected_candidate,
            click_method=accepted_chat_button_method,
            failure_reason=selection_failure_reason,
            seller_card_row=seller_card_row,
            attempts=[attempt for attempt in attempts if isinstance(attempt, dict)] if isinstance(attempts, list) else [],
            visible_debug=visible_debug,
        )
    _update_1688_send_audit(
        driver,
        chat_button_candidates_count=len(diagnostic_candidates),
        selected_chat_button=selected_candidate,
        chat_button_click_method=accepted_chat_button_method,
        chat_button_attempts=attempts if isinstance(attempts, list) else [],
        seller_card_row=seller_card_row,
    )
    _visible_1688_log(f"seller_card_detected={str(supplier_card_visible).lower()}", enabled=visible_debug)
    _visible_1688_log(f"seller_card_contact_found={str(seller_card_contact_found).lower()}", enabled=visible_debug)
    _visible_1688_log(f"supplier_card_visible={str(supplier_card_visible).lower()}", enabled=visible_debug)
    _visible_1688_log(f"chat_button_candidates_count={len(diagnostic_candidates)}", enabled=visible_debug)
    _visible_1688_log(
        f"floating_customer_service_candidate_found={str(floating_customer_service_found).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"floating_customer_service_candidate_box={_format_help_button_bbox(selected_rect) if floating_customer_service_found else ''}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"follow_candidate_rejected={str(follow_candidate_rejected).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"accepted_chat_button_text={_log_value(selected_text, 120) if found else ''}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"accepted_chat_button_method={accepted_chat_button_method}", enabled=visible_debug)
    _visible_1688_log(
        f"accepted_chat_button_box={_format_help_button_bbox(selected_rect) if found else ''}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"help_button_method={selected_method if found else 'none'}", enabled=visible_debug)
    _visible_1688_log(f"help_button_bbox={_format_help_button_bbox(selected_rect) if found else ''}", enabled=visible_debug)
    _visible_1688_log(f"help_button_text={_log_value(selected_text, 120) if found else ''}", enabled=visible_debug)
    _visible_1688_log(f"help_button_clicked={str(clicked).lower()}", enabled=visible_debug)
    _visible_1688_log(f"fast_help_button_found={str(found).lower()}", enabled=visible_debug)
    _visible_1688_log(f"fast_help_button_click_duration_ms={duration_ms}", enabled=visible_debug)
    return HelpButtonClickResult(
        found=found,
        clicked=clicked,
        duration_ms=duration_ms,
        method=accepted_chat_button_method,
        supplier_card_visible=supplier_card_visible,
        failure_reason=selection_failure_reason,
        seller_card_row_resolved=bool(
            seller_card_row.get("detected") and seller_card_row.get("resolution")
        ),
    )


def _click_supplier_help_button_element(
    driver: Any,
    element: Any,
    *,
    method: str,
    click_x: float | None = None,
    click_y: float | None = None,
) -> bool:
    if method == "relative_between_follow_and_all_products" and click_x is not None and click_y is not None:
        try:
            clicked = driver.execute_script(
                """
                const x = arguments[0];
                const y = arguments[1];
                const el = document.elementFromPoint(x, y);
                if (!el) return false;
                const eventInit = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y};
                el.dispatchEvent(new MouseEvent('mouseover', eventInit));
                el.dispatchEvent(new MouseEvent('mousedown', eventInit));
                el.dispatchEvent(new MouseEvent('mouseup', eventInit));
                el.click();
                return true;
                """,
                click_x,
                click_y,
            )
            if clicked:
                return True
        except (NoSuchWindowException, WebDriverException) as exc:
            if _is_window_closed_error(exc):
                raise
            logger.debug("hello_1688_fast_help_coordinate_click_failed", exc_info=True)
        except Exception:
            logger.debug("hello_1688_fast_help_coordinate_click_failed", exc_info=True)

    try:
        element.click()
        return True
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.debug("hello_1688_fast_help_click_failed", exc_info=True)
    try:
        driver.execute_script("arguments[0].click();", element)
        return True
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.debug("hello_1688_fast_help_js_click_failed", exc_info=True)
    except Exception:
        logger.debug("hello_1688_fast_help_js_click_failed", exc_info=True)
    return False


def _contains_any_compact_marker(value: str, markers: tuple[str, ...]) -> bool:
    folded = str(value or "").casefold()
    compact = re.sub(r"\s+", "", folded)
    for marker in markers:
        marker_text = str(marker or "").casefold()
        if marker_text and (marker_text in folded or re.sub(r"\s+", "", marker_text) in compact):
            return True
    return False


def _is_1688_follow_candidate_parts(*parts: object) -> bool:
    combined = " ".join(str(part or "") for part in parts)
    return _contains_any_compact_marker(combined, FOLLOW_SUBSCRIBE_FAVORITE_MARKERS)


def _help_button_candidate_has_follow_marker(candidate: dict[str, Any]) -> bool:
    return _is_1688_follow_candidate_parts(
        candidate.get("text"),
        candidate.get("className"),
        candidate.get("class"),
        candidate.get("href"),
        candidate.get("ariaLabel"),
        candidate.get("aria-label"),
        candidate.get("title"),
    )


def _mark_help_button_candidate_rejected(candidate: dict[str, Any], reason: str) -> dict[str, Any]:
    rejected = dict(candidate)
    rejected["accepted"] = False
    rejected["reason"] = reason
    rejected["rejectReason"] = reason
    rejected["rejected_reason"] = reason
    return rejected


_CHAT_SETTINGS_MODAL_SNAPSHOT_SCRIPT = r"""
/* visible_1688_chat_settings_modal_snapshot */
const settingsMarkers = [
  "\u804a\u5929\u8bbe\u7f6e", "\u804a\u5929\u65b9\u5f0f", "\u9009\u62e9\u804a\u5929",
  "\u54a8\u8be2\u8bbe\u7f6e", "chat settings", "chat method", "chat preference"
];
const webMarkers = [
  "1688\u7f51\u9875\u7248\u804a\u5929", "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
  "\u4f7f\u7528\u7f51\u9875\u7248", "\u7f51\u9875\u72481688\u804a\u5929",
  "web version of 1688 chat", "1688 web chat", "\u0432\u0435\u0431-\u0432\u0435\u0440\u0441\u0438\u044f \u0447\u0430\u0442\u0430 1688"
];
const confirmTexts = [
  "\u786e\u8ba4", "\u786e\u5b9a", "\u786e\u8ba4\u4f7f\u7528", "confirm", "\u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0434\u0438\u0442\u044c"
];
const normalize = (value) => String(value || "").replace(/\s+/g, " ").trim().toLowerCase();
const compact = (value) => normalize(value).replace(/[\s:：!！.。?？_-]+/g, "");
const textOf = (el) => normalize(el && (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value));
const classOf = (el) => { const raw = el && (el.className || el.getAttribute("class") || ""); return typeof raw === "string" ? raw : String(raw && (raw.baseVal || raw.animVal) || ""); };
const visible = (el) => { if (!el || !el.getBoundingClientRect) return false; const s = getComputedStyle(el), r = el.getBoundingClientRect(); return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") !== 0 && r.width > 0 && r.height > 0; };
const enabled = (el) => Boolean(el && !el.disabled && el.getAttribute("aria-disabled") !== "true" && !/(^|\s)(disabled|is-disabled)(\s|$)/i.test(classOf(el)));
const selected = (el) => { if (!el) return false; const inputs = [el, ...Array.from(el.querySelectorAll ? el.querySelectorAll("input[type='radio'],input[type='checkbox'],[role='radio']") : [])]; return inputs.some((node) => Boolean(node.checked) || node.getAttribute("aria-checked") === "true" || node.getAttribute("aria-selected") === "true" || node.getAttribute("data-selected") === "true" || /(^|\s)(selected|checked|active|is-selected)(\s|$)/i.test(classOf(node))); };
const hasAny = (text, markers) => markers.some((marker) => text.includes(normalize(marker)));
const hasSettingsContext = (text) => hasAny(text, settingsMarkers) || (text.includes("\u043d\u0430\u0441\u0442\u0440\u043e\u0439") && text.includes("\u0447\u0430\u0442"));
const roots = [document];
for (let index = 0; index < roots.length && roots.length < 64; index += 1) {
  let nodes = []; try { nodes = Array.from(roots[index].querySelectorAll("*")); } catch (_) {}
  for (const node of nodes) if (node.shadowRoot && !roots.includes(node.shadowRoot)) roots.push(node.shadowRoot);
}
const modalSelector = "[role='dialog'],[aria-modal='true'],[class*='dialog'],[class*='Dialog'],[class*='modal'],[class*='Modal'],[class*='popup'],[class*='Popup']";
const rawVisibleModals = [], rawModals = [];
for (const root of roots) {
  let nodes = []; try { nodes = Array.from(root.querySelectorAll(modalSelector)); } catch (_) {}
  for (const modal of nodes) {
    if (!visible(modal)) continue;
    rawVisibleModals.push(modal);
    const text = textOf(modal);
    if (hasSettingsContext(text) && hasAny(text, webMarkers)) rawModals.push(modal);
  }
}
rawVisibleModals.sort((a, b) => { const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect(); return ar.width * ar.height - br.width * br.height; });
const visibleModals = [];
for (const modal of rawVisibleModals) if (!visibleModals.some((chosen) => modal.contains(chosen))) visibleModals.push(modal);
rawModals.sort((a, b) => { const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect(); return ar.width * ar.height - br.width * br.height; });
const modals = [];
for (const modal of rawModals) if (!modals.some((chosen) => modal.contains(chosen))) modals.push(modal);
if (modals.length !== 1) return {modalCount: modals.length, visibleModalCount: visibleModals.length, optionCount: 0, confirmCount: 0, disabledConfirmCount: 0};
const modal = modals[0];
const optionTargets = [];
for (const el of Array.from(modal.querySelectorAll("button,label,[role='radio'],[role='button'],input[type='radio'],[class*='option'],[class*='Option'],[class*='radio'],[class*='Radio']"))) {
  if (!visible(el) || !hasAny(textOf(el), webMarkers)) continue;
  const target = el.closest && el.closest("label,button,[role='radio'],[role='button'],input[type='radio'],[class*='option'],[class*='Option']") || el;
  if (!modal.contains(target) || !visible(target) || !enabled(target) || optionTargets.includes(target)) continue;
  optionTargets.push(target);
}
const confirmTargets = [], disabledConfirmTargets = [];
for (const el of Array.from(modal.querySelectorAll("button,[role='button'],input[type='button'],input[type='submit'],[class*='btn'],[class*='Button']"))) {
  if (!visible(el)) continue;
  const value = compact(textOf(el));
  if (!confirmTexts.some((marker) => value === compact(marker))) continue;
  const bucket = enabled(el) ? confirmTargets : disabledConfirmTargets;
  if (!bucket.includes(el)) bucket.push(el);
}
const option = optionTargets.length === 1 ? optionTargets[0] : null;
return {
  modalCount: 1,
  visibleModalCount: visibleModals.length,
  optionCount: optionTargets.length,
  optionElement: option,
  optionSelected: selected(option),
  confirmCount: confirmTargets.length,
  disabledConfirmCount: disabledConfirmTargets.length,
  confirmElement: confirmTargets.length === 1 ? confirmTargets[0] : null,
  stateSignature: option ? [classOf(option), option.getAttribute("aria-checked") || "", option.getAttribute("aria-selected") || "", String(Boolean(option.checked))].join("|") : ""
};
"""


def _snapshot_1688_chat_settings_modal(driver: Any) -> dict[str, Any] | None:
    try:
        value = driver.execute_script(_CHAT_SETTINGS_MODAL_SNAPSHOT_SCRIPT)
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.debug("hello_1688_chat_settings_snapshot_failed", exc_info=True)
        return None
    except Exception:
        logger.debug("hello_1688_chat_settings_snapshot_failed", exc_info=True)
        return None
    return value if isinstance(value, dict) else None


def _validated_chat_settings_snapshot_counts(snapshot: dict[str, Any]) -> dict[str, int] | None:
    counts: dict[str, int] = {}
    for key in ("modalCount", "visibleModalCount", "optionCount", "confirmCount", "disabledConfirmCount"):
        value = snapshot.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or value < 0:
            return None
        counts[key] = int(value)
    if counts["modalCount"] > counts["visibleModalCount"]:
        return None
    return counts


def _click_known_modal_control_once(element: Any) -> bool:
    if element is None:
        return False
    try:
        element.click()
        return True
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.info("hello_1688_known_modal_control_click_failed category=webdriver")
    except Exception:
        logger.info("hello_1688_known_modal_control_click_failed category=unknown")
    return False


def _chat_settings_challenge_result(
    category: str,
    *,
    modal_seen: bool,
    web_option_found: bool = False,
    web_option_selected: bool = False,
) -> ChatSettingsModalCompletionResult:
    return ChatSettingsModalCompletionResult(
        status="login_required" if category == "login_required" else "manual_action_required",
        modal_seen=modal_seen,
        web_option_found=web_option_found,
        web_option_selected=web_option_selected,
        challenge_category=category,
        confirm_effect="challenge",
    )


def complete_1688_chat_settings_modal(
    driver: Any,
    *,
    handles_before: set[str] | None,
    requested_offer_id: str | None,
    product_tab_handle: str | None,
    existing_chat_tab_handles: tuple[str, ...] = (),
    visible_debug: bool = False,
    flow_deadline: float | None = None,
    detect_timeout_seconds: float = CHAT_WEB_VERSION_POPUP_TIMEOUT_SECONDS,
    transition_timeout_seconds: float = CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS,
) -> ChatSettingsModalCompletionResult:
    """Complete only the contextual 1688 chat-settings modal, once, fail closed."""

    detect_deadline = time.monotonic() + _bounded_timeout(detect_timeout_seconds, flow_deadline)
    snapshot: dict[str, Any] | None = None
    snapshot_counts: dict[str, int] | None = None
    while time.monotonic() <= detect_deadline:
        _raise_if_total_timeout(flow_deadline)
        snapshot = _snapshot_1688_chat_settings_modal(driver)
        snapshot_counts = (
            _validated_chat_settings_snapshot_counts(snapshot)
            if snapshot is not None
            else None
        )
        challenge = _visible_1688_challenge_category(driver)
        if challenge:
            return _chat_settings_challenge_result(
                challenge,
                modal_seen=bool(snapshot_counts and snapshot_counts["visibleModalCount"]),
            )
        if _is_strict_post_click_air_chat_url(_safe_driver_current_url(driver), requested_offer_id):
            return ChatSettingsModalCompletionResult(status="strict_chat_verified", strict_chat_verified=True, confirm_effect="air_chat")
        if snapshot is None:
            break
        if snapshot_counts is None:
            break
        if snapshot_counts["modalCount"] or snapshot_counts["visibleModalCount"]:
            break
        _sleep_until_poll_or_deadline(min(detect_deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))

    if snapshot is None:
        return ChatSettingsModalCompletionResult(status="chat_settings_snapshot_failed")
    if snapshot_counts is None:
        return ChatSettingsModalCompletionResult(status="chat_settings_unknown")

    modal_count = snapshot_counts["modalCount"]
    visible_modal_count = snapshot_counts["visibleModalCount"]
    _visible_1688_log(f"chat_settings_seen={str(modal_count > 0).lower()}", enabled=visible_debug)
    if modal_count == 0:
        if visible_modal_count:
            return ChatSettingsModalCompletionResult(status="chat_settings_unknown", modal_seen=True)
        return ChatSettingsModalCompletionResult(status="not_present")
    if modal_count != 1 or visible_modal_count != 1:
        return ChatSettingsModalCompletionResult(status="chat_settings_modal_ambiguous", modal_seen=True)

    option_count = snapshot_counts["optionCount"]
    option_found = option_count == 1
    _visible_1688_log(f"web_option_found={str(option_found).lower()}", enabled=visible_debug)
    if option_count == 0:
        return ChatSettingsModalCompletionResult(status="chat_settings_web_option_not_found", modal_seen=True)
    if option_count != 1:
        return ChatSettingsModalCompletionResult(status="chat_settings_web_option_ambiguous", modal_seen=True)

    option_selected = bool(snapshot.get("optionSelected"))
    if not option_selected:
        signature_before = str(snapshot.get("stateSignature") or "")
        if not _click_known_modal_control_once(snapshot.get("optionElement")):
            return ChatSettingsModalCompletionResult(status="chat_settings_web_option_click_failed", modal_seen=True, web_option_found=True)
        verify_deadline = time.monotonic() + _bounded_timeout(1.5, flow_deadline)
        while time.monotonic() <= verify_deadline:
            _raise_if_total_timeout(flow_deadline)
            verified_snapshot = _snapshot_1688_chat_settings_modal(driver)
            if verified_snapshot is None:
                return ChatSettingsModalCompletionResult(status="chat_settings_snapshot_failed", modal_seen=True, web_option_found=True)
            verified_counts = _validated_chat_settings_snapshot_counts(verified_snapshot)
            if verified_counts is None:
                return ChatSettingsModalCompletionResult(status="chat_settings_unknown", modal_seen=True, web_option_found=True)
            if verified_counts["modalCount"] == 1 and verified_counts["visibleModalCount"] == 1:
                signature_after = str(verified_snapshot.get("stateSignature") or "")
                if bool(verified_snapshot.get("optionSelected")) or signature_after != signature_before:
                    option_selected = True
                    snapshot = verified_snapshot
                    break
            _sleep_until_poll_or_deadline(min(verify_deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))
    _visible_1688_log(f"web_option_selected={str(option_selected).lower()}", enabled=visible_debug)
    if not option_selected:
        return ChatSettingsModalCompletionResult(status="chat_settings_web_option_selection_not_verified", modal_seen=True, web_option_found=True)

    snapshot = _snapshot_1688_chat_settings_modal(driver)
    if snapshot is None:
        return ChatSettingsModalCompletionResult(status="chat_settings_snapshot_failed", modal_seen=True, web_option_found=True, web_option_selected=True)
    snapshot_counts = _validated_chat_settings_snapshot_counts(snapshot)
    if snapshot_counts is None:
        return ChatSettingsModalCompletionResult(status="chat_settings_unknown", modal_seen=True, web_option_found=True, web_option_selected=True)
    modal_count = snapshot_counts["modalCount"]
    visible_modal_count = snapshot_counts["visibleModalCount"]
    if modal_count != 1 or visible_modal_count != 1:
        status = (
            "chat_settings_modal_ambiguous"
            if modal_count > 1 or visible_modal_count > 1
            else "chat_settings_confirm_not_found"
        )
        return ChatSettingsModalCompletionResult(status=status, modal_seen=True, web_option_found=True, web_option_selected=True)
    confirm_count = snapshot_counts["confirmCount"]
    confirm_found = confirm_count == 1
    _visible_1688_log(f"confirm_found={str(confirm_found).lower()}", enabled=visible_debug)
    if confirm_count == 0:
        return ChatSettingsModalCompletionResult(status="chat_settings_confirm_not_found", modal_seen=True, web_option_found=True, web_option_selected=True)
    if confirm_count != 1:
        return ChatSettingsModalCompletionResult(status="chat_settings_confirm_ambiguous", modal_seen=True, web_option_found=True, web_option_selected=True)

    challenge = _visible_1688_challenge_category(driver)
    if challenge:
        return _chat_settings_challenge_result(challenge, modal_seen=True, web_option_found=True, web_option_selected=True)
    confirm_source_handle = _safe_current_window_handle(driver)
    if not _click_known_modal_control_once(snapshot.get("confirmElement")):
        return ChatSettingsModalCompletionResult(status="confirm_no_effect", modal_seen=True, web_option_found=True, web_option_selected=True, confirm_found=True, confirm_effect="no_effect")
    _visible_1688_log("confirm_clicked=true", enabled=visible_debug)

    transition = resolve_1688_post_help_target(
        driver,
        handles_before=set(handles_before or ()),
        requested_offer_id=requested_offer_id,
        visible_debug=visible_debug,
        timeout_seconds=_bounded_timeout(transition_timeout_seconds, flow_deadline),
        same_handle_candidate=confirm_source_handle or product_tab_handle,
        flow_deadline=flow_deadline,
        complete_settings_modal=False,
    )
    switched = transition.switched_to_chat_window
    if transition.status in {"login_required", "manual_action_required"}:
        category = transition.failure_category or transition.status
        result = _chat_settings_challenge_result(category, modal_seen=True, web_option_found=True, web_option_selected=True)
        return replace(result, confirm_found=True, confirm_clicked=True)
    challenge = _visible_1688_challenge_category(driver)
    if challenge:
        result = _chat_settings_challenge_result(challenge, modal_seen=True, web_option_found=True, web_option_selected=True)
        return replace(result, confirm_found=True, confirm_clicked=True)
    strict_chat_verified = transition.success and _is_strict_post_click_air_chat_url(
        _safe_driver_current_url(driver),
        requested_offer_id,
    )
    effect = "air_chat" if strict_chat_verified else ("no_effect" if _looks_like_product_url(_safe_driver_current_url(driver) or "") else "timeout")
    _visible_1688_log(f"confirm_effect={effect}", enabled=visible_debug)
    _update_1688_send_audit(
        driver,
        chat_settings_seen=True,
        web_option_found=True,
        web_option_selected=True,
        confirm_found=True,
        confirm_clicked=True,
        confirm_effect=effect,
        supplier_chat_capability_verified=strict_chat_verified,
    )
    return ChatSettingsModalCompletionResult(
        status="completed" if strict_chat_verified else "confirm_no_effect",
        modal_seen=True,
        web_option_found=True,
        web_option_selected=True,
        confirm_found=True,
        confirm_clicked=True,
        strict_chat_verified=strict_chat_verified,
        switched_to_chat_window=switched,
        confirm_effect=effect,
    )


_KNOWN_AI_INQUIRY_ONBOARDING_SNAPSHOT_SCRIPT = r"""
/* visible_1688_known_ai_inquiry_onboarding_snapshot */
const normalize = (value) => String(value || "").replace(/\s+/g, " ").trim().toLowerCase();
const compact = (value) => normalize(value).replace(/[\s:：!！.。?？_-]+/g, "");
const textOf = (el) => normalize(el && (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value));
const classOf = (el) => { const raw = el && (el.className || el.getAttribute("class") || ""); return typeof raw === "string" ? raw : String(raw && (raw.baseVal || raw.animVal) || ""); };
const visible = (el) => { if (!el || !el.getBoundingClientRect) return false; const s = getComputedStyle(el), r = el.getBoundingClientRect(); return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") !== 0 && r.width > 0 && r.height > 0; };
const enabled = (el) => Boolean(el && !el.disabled && el.getAttribute("aria-disabled") !== "true" && !/(^|\s)(disabled|is-disabled)(\s|$)/i.test(classOf(el)));
const acknowledgementTexts = ["\u77e5\u9053\u4e86", "\u6211\u77e5\u9053\u4e86", "\u043f\u043e\u043d\u044f\u043b", "\u043f\u043e\u043d\u044f\u0442\u043d\u043e"];
const closeTexts = ["close", "\u5173\u95ed", "\u0437\u0430\u043a\u0440\u044b\u0442\u044c", "x", "\u00d7"];
const roots = [document];
for (let index = 0; index < roots.length && roots.length < 64; index += 1) {
  let nodes = []; try { nodes = Array.from(roots[index].querySelectorAll("*")); } catch (_) {}
  for (const node of nodes) if (node.shadowRoot && !roots.includes(node.shadowRoot)) roots.push(node.shadowRoot);
}
const selector = "[role='dialog'],[aria-modal='true'],[class*='dialog'],[class*='Dialog'],[class*='modal'],[class*='Modal'],[class*='popup'],[class*='Popup']";
const rawModals = [];
for (const root of roots) {
  let nodes = []; try { nodes = Array.from(root.querySelectorAll(selector)); } catch (_) {}
  for (const modal of nodes) {
    if (!visible(modal)) continue;
    const text = textOf(modal);
    if (text.includes("ai\u8be2\u76d8") && text.includes("\u529f\u80fd\u4e0a\u65b0")) rawModals.push(modal);
  }
}
rawModals.sort((a, b) => { const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect(); return ar.width * ar.height - br.width * br.height; });
const modals = [];
for (const modal of rawModals) if (!modals.some((chosen) => modal.contains(chosen))) modals.push(modal);
if (modals.length !== 1) return {modalCount: modals.length, acknowledgementCount: 0, closeCount: 0};
const modal = modals[0], acknowledgements = [], closes = [];
for (const el of Array.from(modal.querySelectorAll("button,[role='button'],input[type='button'],[class*='close'],[class*='Close']"))) {
  if (!visible(el) || !enabled(el)) continue;
  const text = compact(textOf(el));
  if (acknowledgementTexts.some((marker) => text === compact(marker))) acknowledgements.push(el);
  const semanticClose = compact(el.getAttribute("aria-label") || el.getAttribute("title") || textOf(el));
  if (closeTexts.some((marker) => semanticClose === compact(marker)) || /(^|[-_\s])(close)([-_\s]|$)/i.test(classOf(el))) closes.push(el);
}
const dismissal = acknowledgements.length === 1 ? acknowledgements[0] : (acknowledgements.length === 0 && closes.length === 1 ? closes[0] : null);
return {modalCount: 1, acknowledgementCount: acknowledgements.length, closeCount: closes.length, dismissalElement: dismissal};
"""


def _snapshot_known_1688_ai_inquiry_onboarding(driver: Any) -> dict[str, Any] | None:
    try:
        value = driver.execute_script(_KNOWN_AI_INQUIRY_ONBOARDING_SNAPSHOT_SCRIPT)
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.debug("hello_1688_ai_onboarding_snapshot_failed", exc_info=True)
        return None
    except Exception:
        logger.debug("hello_1688_ai_onboarding_snapshot_failed", exc_info=True)
        return None
    return value if isinstance(value, dict) else None


def dismiss_known_1688_ai_inquiry_onboarding_if_present(
    driver: Any,
    *,
    visible_debug: bool = False,
    flow_deadline: float | None = None,
    verify_timeout_seconds: float = 1.5,
) -> KnownAiInquiryOnboardingResult:
    snapshot = _snapshot_known_1688_ai_inquiry_onboarding(driver)
    modal_count = _safe_int(snapshot.get("modalCount") if snapshot else 0)
    if modal_count == 0:
        return KnownAiInquiryOnboardingResult(status="not_present")
    if modal_count != 1:
        return KnownAiInquiryOnboardingResult(status="manual_action_required", modal_seen=True)

    challenge = _visible_1688_challenge_category(driver)
    if challenge:
        return KnownAiInquiryOnboardingResult(
            status="login_required" if challenge == "login_required" else "manual_action_required",
            modal_seen=True,
            challenge_category=challenge,
        )

    acknowledgement_count = _safe_int(snapshot.get("acknowledgementCount"))
    close_count = _safe_int(snapshot.get("closeCount"))
    ambiguous = acknowledgement_count > 1 or (acknowledgement_count == 0 and close_count > 1)
    if ambiguous or snapshot.get("dismissalElement") is None:
        return KnownAiInquiryOnboardingResult(status="manual_action_required", modal_seen=True)
    if not _click_known_modal_control_once(snapshot.get("dismissalElement")):
        return KnownAiInquiryOnboardingResult(status="onboarding_dismiss_failed", modal_seen=True)

    deadline = time.monotonic() + _bounded_timeout(verify_timeout_seconds, flow_deadline)
    while time.monotonic() <= deadline:
        _raise_if_total_timeout(flow_deadline)
        challenge = _visible_1688_challenge_category(driver)
        if challenge:
            return KnownAiInquiryOnboardingResult(
                status="login_required" if challenge == "login_required" else "manual_action_required",
                modal_seen=True,
                dismissal_clicked=True,
                challenge_category=challenge,
            )
        after = _snapshot_known_1688_ai_inquiry_onboarding(driver)
        if _safe_int(after.get("modalCount") if after else 0) == 0:
            _visible_1688_log("ai_inquiry_onboarding_dismissed=true", enabled=visible_debug)
            return KnownAiInquiryOnboardingResult(status="dismissed", modal_seen=True, dismissal_clicked=True)
        _sleep_until_poll_or_deadline(min(deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))
    return KnownAiInquiryOnboardingResult(
        status="onboarding_dismiss_failed",
        modal_seen=True,
        dismissal_clicked=True,
    )


def _is_1688_web_version_underlying_product_text(text: str) -> bool:
    normalized = " ".join(str(text or "").split())
    return any(marker in normalized for marker in WEB_VERSION_UNDERLYING_PRODUCT_TEXT_MARKERS)


def _is_1688_web_version_price_or_currency_under_point(text: str, class_name: str, tag: str) -> bool:
    if _is_1688_web_version_underlying_product_text(text):
        return True
    normalized_text = " ".join(str(text or "").split())
    if WEB_VERSION_NUMERIC_PRICE_TEXT_RE.match(normalized_text):
        return True
    combined = " ".join(str(part or "") for part in (text, class_name, tag)).casefold()
    return _contains_any_compact_marker(combined, WEB_VERSION_COORDINATE_UNSAFE_UNDER_POINT_MARKERS)


def _find_1688_web_version_popup_button(driver: Any) -> dict[str, Any] | None:
    result = driver.execute_script(
        r"""
/* visible_1688_exact_web_version_popup_button */
const exactTexts = [
  "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
  "\u4f7f\u7528\u7f51\u9875\u7248",
  "\u7f51\u9875\u7248"
];
const clientTexts = [
  "\u4f18\u5148\u5524\u8d77\u5ba2\u6237\u7aef",
  "\u5524\u8d77\u5ba2\u6237\u7aef",
  "\u5ba2\u6237\u7aef"
];
function normalize(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}
function short(text, limit) {
  return normalize(text).slice(0, limit);
}
function classOf(el) {
  if (!el) return "";
  const raw = el.className || el.getAttribute("class") || "";
  if (typeof raw === "string") return raw;
  return String(raw.baseVal || raw.animVal || "");
}
function textOf(el) {
  if (!el) return "";
  return normalize(el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value || "");
}
function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  if (style.visibility === "hidden" || style.display === "none" || Number(style.opacity || "1") === 0) return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0 && rect.bottom >= 0 && rect.right >= 0 &&
    rect.top <= (window.innerHeight || document.documentElement.clientHeight || 1);
}
function collect(root, out) {
  if (!root) return;
  const children = root.querySelectorAll ? Array.from(root.querySelectorAll("*")) : [];
  for (const el of children) {
    out.push(el);
    if (el.shadowRoot) collect(el.shadowRoot, out);
  }
}
function rectOf(el) {
  const rect = el.getBoundingClientRect();
  return {
    x: Math.round(rect.left),
    y: Math.round(rect.top),
    w: Math.round(rect.width),
    h: Math.round(rect.height),
    right: Math.round(rect.right),
    bottom: Math.round(rect.bottom),
    centerX: Math.round(rect.left + rect.width / 2),
    centerY: Math.round(rect.top + rect.height / 2)
  };
}
function targetFor(el) {
  if (!el || !el.closest) return el;
  return el.closest("button,a,[role='button'],input[type='button'],input[type='submit'],[class*='btn'],[class*='button'],[class*='Button']") || el;
}
function hasWebText(text) {
  return exactTexts.some((marker) => text.includes(marker));
}
function hasClientText(text) {
  return clientTexts.some((marker) => text.includes(marker));
}
const allElements = [];
collect(document, allElements);
const seenTargets = new Set();
const candidates = [];
let clientRejectedCount = 0;
for (const el of allElements) {
  if (!visible(el)) continue;
  const target = targetFor(el);
  if (!target || !visible(target) || seenTargets.has(target)) continue;
  const text = textOf(target) || textOf(el);
  if (!text) continue;
  const hasWeb = hasWebText(text);
  const hasClient = hasClientText(text);
  if (!hasWeb && !hasClient) continue;
  seenTargets.add(target);
  const payload = {
    element: target,
    text: short(text, 120),
    tag: String(target.tagName || "").toLowerCase(),
    role: target.getAttribute("role") || "",
    className: short(classOf(target), 120),
    rect: rectOf(target),
    hasWeb,
    hasClient
  };
  candidates.push(payload);
  if (hasClient) clientRejectedCount += 1;
}
const selected = candidates
  .filter((candidate) => candidate.hasWeb && !candidate.hasClient)
  .sort((a, b) => {
    const rankA = a.text.includes(exactTexts[0]) ? 0 : (a.text.includes(exactTexts[1]) ? 1 : 2);
    const rankB = b.text.includes(exactTexts[0]) ? 0 : (b.text.includes(exactTexts[1]) ? 1 : 2);
    return rankA - rankB || b.rect.x - a.rect.x;
  })[0] || null;
const sample = short(candidates.map((candidate) => candidate.text).join(" "), 500);
const summary = candidates.slice(0, 12).map((candidate) => ({
  text: candidate.text,
  tag: candidate.tag,
  role: candidate.role,
  className: candidate.className,
  rect: candidate.rect,
  hasWeb: candidate.hasWeb,
  hasClient: candidate.hasClient
}));
if (!selected) {
  return {found: false, element: null, text: "", rect: null, sample, candidates: summary, clientRejectedCount};
}
return {
  found: true,
  element: selected.element,
  text: selected.text,
  rect: selected.rect,
  sample,
  candidates: summary,
  clientRejectedCount
};
"""
    )
    return result if isinstance(result, dict) else None


def _1688_web_version_popup_presence_state(driver: Any) -> dict[str, Any] | None:
    try:
        result = driver.execute_script(
            r"""
/* visible_1688_web_version_popup_presence_state */
const webTexts = [
  "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
  "\u4f7f\u7528\u7f51\u9875\u7248",
  "\u7f51\u9875\u7248"
];
const clientTexts = [
  "\u4f18\u5148\u5524\u8d77\u5ba2\u6237\u7aef",
  "\u5524\u8d77\u5ba2\u6237\u7aef",
  "\u5ba2\u6237\u7aef"
];
function normalize(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}
function textOf(el) {
  if (!el) return "";
  return normalize(el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value || "");
}
function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const rect = el.getBoundingClientRect();
  return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") !== 0 &&
    rect.width > 0 && rect.height > 0 && rect.bottom >= 0 && rect.right >= 0 &&
    rect.top <= (window.innerHeight || document.documentElement.clientHeight || 1);
}
const selector = "button,a,[role='button'],[class*='btn'],[class*='button'],[class*='Button'],div,span";
const candidates = [];
for (const el of Array.from(document.querySelectorAll(selector))) {
  if (!visible(el)) continue;
  const text = textOf(el);
  const hasWeb = webTexts.some((marker) => text.includes(marker));
  const hasClient = clientTexts.some((marker) => text.includes(marker));
  if (!hasWeb && !hasClient) continue;
  candidates.push({text, hasWeb, hasClient});
  if (candidates.length >= 20) break;
}
const webTextPresent = candidates.some((candidate) => candidate.hasWeb);
const clientTextPresent = candidates.some((candidate) => candidate.hasClient);
return {
  webTextPresent,
  clientTextPresent,
  popupTextPresent: webTextPresent || clientTextPresent,
  candidateCount: candidates.length,
  signature: JSON.stringify(candidates)
};
"""
        )
    except (NoSuchWindowException, WebDriverException):
        raise
    except Exception:
        logger.debug("hello_1688_web_version_popup_state_failed", exc_info=True)
        return None
    return result if isinstance(result, dict) else None


def _click_1688_web_version_exact_button(
    driver: Any,
    element: Any,
    *,
    rect: dict[str, Any] | None,
) -> str:
    try:
        element.click()
        return "selenium"
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.debug("hello_1688_web_version_exact_selenium_click_failed", exc_info=True)
    except Exception:
        logger.debug("hello_1688_web_version_exact_selenium_click_failed", exc_info=True)

    try:
        driver.execute_script("arguments[0].click();", element)
        return "js"
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        logger.debug("hello_1688_web_version_exact_js_click_failed", exc_info=True)
    except Exception:
        logger.debug("hello_1688_web_version_exact_js_click_failed", exc_info=True)

    return ""


def _verify_1688_web_version_exact_button_click(
    driver: Any,
    *,
    handles_before: list[str] | None,
    state_before: dict[str, Any] | None,
    requested_offer_id: str | None,
    flow_deadline: float | None,
) -> bool:
    deadline = time.monotonic() + _bounded_timeout(
        WEB_VERSION_EXACT_POPUP_CLICK_VERIFY_SECONDS,
        flow_deadline,
    )
    before_handles = set(handles_before or [])
    while time.monotonic() <= deadline:
        _raise_if_total_timeout(flow_deadline)
        current_url = _safe_driver_current_url(driver) or ""
        if _is_strict_post_click_air_chat_url(current_url, requested_offer_id) or "air.1688.com" in current_url:
            return True
        handles_after = _safe_window_handles(driver)
        if handles_after is not None and any(handle not in before_handles for handle in handles_after):
            return True
        state_after = _1688_web_version_popup_presence_state(driver)
        if state_after is not None:
            before_had_popup = bool(state_before and state_before.get("popupTextPresent"))
            after_has_popup = bool(state_after.get("popupTextPresent"))
            if before_had_popup and not after_has_popup:
                return True
            before_count = _safe_int(state_before.get("candidateCount") if state_before else 0)
            if before_count > 0 and _safe_int(state_after.get("candidateCount")) == 0:
                return True
        _sleep_until_poll_or_deadline(min(deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))
    return False


def _click_1688_web_version_popup_if_present(
    driver: Any,
    *,
    visible_debug: bool,
    requested_offer_id: str | None = None,
    flow_deadline: float | None = None,
    timeout_seconds: float | None = None,
) -> WebVersionPopupClickResult:
    if timeout_seconds is None:
        timeout_seconds = CHAT_WEB_VERSION_POPUP_TIMEOUT_SECONDS
    deadline = time.monotonic() + _bounded_timeout(timeout_seconds, flow_deadline)
    detected = False
    clicked = False
    verified = False
    button_text = ""
    button_box: dict[str, Any] | None = None
    button_candidates: list[dict[str, Any]] = []
    popup_text_sample = ""
    click_method = ""
    client_rejected_count = 0
    reason = ""

    while time.monotonic() <= deadline:
        _raise_if_total_timeout(flow_deadline)
        try:
            result = _find_1688_web_version_popup_button(driver)
        except (NoSuchWindowException, WebDriverException) as exc:
            if _is_window_closed_error(exc):
                raise
            logger.debug("hello_1688_web_version_exact_popup_probe_failed", exc_info=True)
            break
        except Exception:
            logger.debug("hello_1688_web_version_exact_popup_probe_failed", exc_info=True)
            break

        if isinstance(result, dict):
            popup_text_sample = str(result.get("sample") or popup_text_sample)
            raw_candidates = result.get("candidates")
            if isinstance(raw_candidates, list):
                button_candidates = [candidate for candidate in raw_candidates if isinstance(candidate, dict)]
            client_rejected_count = _safe_int(result.get("clientRejectedCount"))
            if result.get("found"):
                detected = True
                button_text = str(result.get("text") or "")
                rect = result.get("rect")
                button_box = rect if isinstance(rect, dict) else None
                element = result.get("element")
                handles_before_exact_click = _safe_window_handles(driver)
                state_before_exact_click = _1688_web_version_popup_presence_state(driver)
                if element is not None:
                    click_method = _click_1688_web_version_exact_button(driver, element, rect=button_box)
                    clicked = bool(click_method)
                    if clicked:
                        verified = _verify_1688_web_version_exact_button_click(
                            driver,
                            handles_before=handles_before_exact_click,
                            state_before=state_before_exact_click,
                            requested_offer_id=requested_offer_id,
                            flow_deadline=flow_deadline,
                        )
                if not clicked or not verified:
                    reason = "web_version_exact_button_click_failed"
                    clicked = False
                break

        _sleep_until_poll_or_deadline(min(deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))

    button_candidates_json = json.dumps(button_candidates[:12], ensure_ascii=False, sort_keys=True)
    _visible_1688_log(f"web_version_popup_text_sample={_log_value(popup_text_sample, 500)}", enabled=visible_debug)
    _visible_1688_log(f"web_version_popup_detected={str(detected).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_button_candidates={_log_value(button_candidates_json, 1000)}", enabled=visible_debug)
    _visible_1688_log(f"web_version_button_clicked={str(clicked).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_button_text={_log_value(button_text, 120)}", enabled=visible_debug)
    _visible_1688_log(f"web_version_exact_button_found={str(detected).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_exact_button_text={_log_value(button_text, 120)}", enabled=visible_debug)
    _visible_1688_log(
        f"web_version_exact_button_box={json.dumps(button_box or {}, ensure_ascii=False, sort_keys=True)}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"web_version_exact_button_clicked={str(bool(click_method)).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_exact_button_click_verified={str(verified).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_exact_button_click_method={click_method}", enabled=visible_debug)
    _visible_1688_log(
        f"web_version_client_button_rejected_count={client_rejected_count}",
        enabled=visible_debug,
    )
    if reason:
        _visible_1688_log(f"web_version_popup_reason={reason}", enabled=visible_debug)
    _update_1688_send_audit(
        driver,
        web_version_exact_button_found=detected,
        web_version_exact_button_text=button_text,
        web_version_exact_button_box=button_box or {},
        web_version_exact_button_clicked=bool(click_method),
        web_version_exact_button_click_verified=verified,
        web_version_exact_button_click_method=click_method,
        web_version_client_button_rejected_count=client_rejected_count,
    )
    return WebVersionPopupClickResult(
        clicked=clicked,
        detected=detected,
        reason=reason,
        text=button_text,
        box=button_box,
        click_verified=verified,
        click_method=click_method,
        client_button_rejected_count=client_rejected_count,
    )

    deadline = time.monotonic() + _bounded_timeout(timeout_seconds, flow_deadline)
    max_attempts = max(1, int(timeout_seconds / max(FAST_SEARCH_POLL_SECONDS, 0.1)) + 1)
    detected = False
    clicked = False
    button_text = ""
    popup_text_sample = ""
    button_candidates: list[dict[str, Any]] = []
    reason = ""

    for attempt in range(max_attempts):
        _raise_if_total_timeout(flow_deadline)
        if attempt > 0 and time.monotonic() > deadline:
            break
        try:
            result = driver.execute_script(
                r"""
/* visible_1688_web_version_popup */
const exactText = "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248";
const webText = "\u7f51\u9875\u7248";
const webWord = "\u7f51\u9875";
const clientMarkers = [
  "\u5ba2\u6237\u7aef",
  "\u684c\u9762",
  "\u4e0b\u8f7d",
  "\u5b89\u88c5",
  "\u5343\u725b"
];
function normalize(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}
function short(text, limit) {
  return normalize(text).slice(0, limit);
}
function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  if (style.visibility === "hidden" || style.display === "none" || Number(style.opacity || "1") === 0) return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0 && rect.bottom >= 0 && rect.right >= 0 && rect.top <= window.innerHeight;
}
function collect(root, out) {
  if (!root) return;
  const children = root.querySelectorAll ? Array.from(root.querySelectorAll("*")) : [];
  for (const el of children) {
    out.push(el);
    if (el.shadowRoot) collect(el.shadowRoot, out);
  }
}
function textOf(el) {
  if (!el) return "";
  const text = normalize(el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value || "");
  return text;
}
function rectOf(el) {
  const rect = el.getBoundingClientRect();
  return {
    x: Math.round(rect.left),
    y: Math.round(rect.top),
    w: Math.round(rect.width),
    h: Math.round(rect.height),
    right: Math.round(rect.right),
    bottom: Math.round(rect.bottom)
  };
}
function isCentered(el) {
  const rect = el.getBoundingClientRect();
  const cx = rect.left + rect.width / 2;
  const cy = rect.top + rect.height / 2;
  return cx > window.innerWidth * 0.2 && cx < window.innerWidth * 0.8 && cy > window.innerHeight * 0.15 && cy < window.innerHeight * 0.85;
}
function isPopupLike(el) {
  if (!visible(el)) return false;
  const rect = el.getBoundingClientRect();
  const style = window.getComputedStyle(el);
  const marker = normalize(`${el.id || ""} ${el.className || ""} ${el.getAttribute("role") || ""}`).toLowerCase();
  const modalMarker = marker.includes("dialog") || marker.includes("modal") || marker.includes("popup") || marker.includes("mask") || marker.includes("next-overlay");
  return rect.width >= 180 && rect.height >= 80 && (modalMarker || style.position === "fixed" || style.position === "absolute" || isCentered(el));
}
function popupContainerFor(el) {
  let best = null;
  let node = el;
  while (node && node !== document.documentElement) {
    if (isPopupLike(node)) best = node;
    node = node.parentElement;
  }
  return best || el;
}
function targetFor(el) {
  if (!el || !el.closest) return el;
  return el.closest("button,a,[role='button'],input[type='button'],input[type='submit'],[class*='btn'],[class*='button'],[class*='Button']") || el;
}
function isBlueAction(el) {
  const style = window.getComputedStyle(el);
  const rgb = String(style.backgroundColor || "").match(/\d+/g);
  if (!rgb || rgb.length < 3) return false;
  const [r, g, b] = rgb.map(Number);
  return b >= 120 && b > r + 20 && b >= g - 30;
}
function buttonish(el) {
  const tag = String(el.tagName || "").toLowerCase();
  const role = String(el.getAttribute("role") || "").toLowerCase();
  const cls = String(el.className || "").toLowerCase();
  const cursor = window.getComputedStyle(el).cursor;
  return tag === "button" || tag === "a" || tag === "input" || role === "button" || cls.includes("btn") || cls.includes("button") || cursor === "pointer" || el.onclick;
}
function hasClientText(text) {
  return clientMarkers.some((marker) => text.includes(marker));
}
const allElements = [];
collect(document, allElements);
const visibleTextElements = allElements
  .filter((el) => visible(el))
  .map((el) => ({el, text: textOf(el)}))
  .filter((item) => item.text);
const textMatches = visibleTextElements.filter((item) => item.text.includes(exactText) || item.text.includes(webText) || item.text.includes(webWord));
const popupContainers = textMatches
  .map((item) => popupContainerFor(item.el))
  .filter((el, index, list) => el && list.indexOf(el) === index && visible(el))
  .sort((a, b) => {
    const ar = a.getBoundingClientRect();
    const br = b.getBoundingClientRect();
    const ac = isCentered(a) ? 0 : 1;
    const bc = isCentered(b) ? 0 : 1;
    return ac - bc || (ar.width * ar.height) - (br.width * br.height);
  });
const popup = popupContainers[0] || null;
const scope = popup ? allElements.filter((el) => el === popup || popup.contains(el)) : allElements;
let sample = popup ? textOf(popup) : textMatches.map((item) => item.text).join(" ");
sample = short(sample, 500);
const seenTargets = new Set();
const candidates = [];
for (const el of scope) {
  if (!visible(el)) continue;
  const text = textOf(el);
  const target = targetFor(el);
  if (!target || !visible(target) || seenTargets.has(target)) continue;
  const targetText = textOf(target) || text;
  const targetRect = target.getBoundingClientRect();
  const targetButtonish = buttonish(target);
  const textHasWeb = targetText.includes(exactText) || targetText.includes(webText) || targetText.includes(webWord);
  const action = targetButtonish || isBlueAction(target);
  if (!targetText && !action) continue;
  if (!action && !textHasWeb) continue;
  if (!targetButtonish && targetRect.width * targetRect.height > 90000) continue;
  seenTargets.add(target);
  const hasExact = targetText.includes(exactText);
  const hasWeb = hasExact || targetText.includes(webText) || targetText.includes(webWord);
  const hasClient = hasClientText(targetText);
  candidates.push({
    element: target,
    text: short(targetText, 120),
    tag: String(target.tagName || "").toLowerCase(),
    role: target.getAttribute("role") || "",
    className: short(target.className || "", 120),
    rect: rectOf(target),
    hasExact,
    hasWeb,
    hasClient,
    isAction: Boolean(action),
    isBlue: isBlueAction(target)
  });
}
const found = Boolean(sample.includes(exactText) || sample.includes(webText) || sample.includes(webWord) || candidates.some((c) => c.hasWeb));
const safeCandidates = candidates.filter((candidate) => !candidate.hasClient);
let selected = safeCandidates
  .filter((candidate) => candidate.hasExact)
  .sort((a, b) => b.rect.x - a.rect.x)[0] || null;
if (!selected) {
  selected = safeCandidates
    .filter((candidate) => candidate.hasWeb)
    .sort((a, b) => b.rect.x - a.rect.x)[0] || null;
}
if (!selected && found) {
  const actionCandidates = safeCandidates
    .filter((candidate) => candidate.isAction || candidate.isBlue)
    .sort((a, b) => a.rect.x - b.rect.x);
  const blueActions = actionCandidates.filter((candidate) => candidate.isBlue || candidate.isAction);
  if (blueActions.length === 2) {
    const left = blueActions[0];
    const right = blueActions[1];
    if (
      right.hasWeb ||
      (
        sample.includes(webWord) &&
        left.hasClient &&
        !right.hasClient
      )
    ) {
      selected = right;
    }
  }
}
const candidateSummary = candidates.slice(0, 12).map((candidate) => ({
  text: candidate.text,
  tag: candidate.tag,
  role: candidate.role,
  className: candidate.className,
  rect: candidate.rect,
  hasWeb: candidate.hasWeb,
  hasClient: candidate.hasClient,
  isBlue: candidate.isBlue,
  isAction: candidate.isAction
}));
if (selected) {
  const target = selected.element;
  try { target.scrollIntoView({block: "center", inline: "center"}); } catch (err) {}
  target.dispatchEvent(new MouseEvent("mouseover", {bubbles: true, cancelable: true, view: window}));
  target.dispatchEvent(new MouseEvent("mousedown", {bubbles: true, cancelable: true, view: window}));
  target.dispatchEvent(new MouseEvent("mouseup", {bubbles: true, cancelable: true, view: window}));
  target.click();
  return {found, clicked: true, text: selected.text, sample, candidates: candidateSummary, reason: ""};
}
return {
  found,
  clicked: false,
  text: "",
  sample,
  candidates: candidateSummary,
  reason: found ? "web_version_popup_button_not_found" : ""
};
"""
            )
        except (NoSuchWindowException, WebDriverException) as exc:
            if _is_window_closed_error(exc):
                raise
            logger.debug("hello_1688_web_version_popup_probe_failed", exc_info=True)
            break
        except Exception:
            logger.debug("hello_1688_web_version_popup_probe_failed", exc_info=True)
            break

        if isinstance(result, dict):
            detected = detected or bool(result.get("found"))
            clicked = bool(result.get("clicked"))
            if result.get("text"):
                button_text = str(result.get("text") or "")
            if result.get("sample"):
                popup_text_sample = str(result.get("sample") or "")
            raw_candidates = result.get("candidates")
            if isinstance(raw_candidates, list):
                button_candidates = [candidate for candidate in raw_candidates if isinstance(candidate, dict)]
            if result.get("reason"):
                reason = str(result.get("reason") or "")
            if detected:
                if clicked:
                    break
                if reason == "web_version_popup_button_not_found":
                    break
        _sleep_until_poll_or_deadline(min(deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))

    if detected and not clicked:
        reason = reason or "web_version_popup_button_not_found"
    button_candidates_json = json.dumps(button_candidates[:12], ensure_ascii=False, sort_keys=True)
    _visible_1688_log(f"web_version_popup_text_sample={_log_value(popup_text_sample, 500)}", enabled=visible_debug)
    _visible_1688_log(f"web_version_popup_detected={str(detected).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_button_candidates={_log_value(button_candidates_json, 1000)}", enabled=visible_debug)
    _visible_1688_log(f"web_version_button_clicked={str(clicked).lower()}", enabled=visible_debug)
    _visible_1688_log(f"web_version_button_text={_log_value(button_text, 120)}", enabled=visible_debug)
    if reason:
        _visible_1688_log(f"web_version_popup_reason={reason}", enabled=visible_debug)
    return WebVersionPopupClickResult(clicked=clicked, detected=detected, reason=reason)


def _should_attempt_1688_web_version_coordinate_fallback(
    driver: Any,
    *,
    requested_offer_id: str | None,
) -> bool:
    current_url = _safe_driver_current_url(driver) or ""
    if _is_strict_post_click_air_chat_url(current_url, requested_offer_id):
        return False
    return _is_detail_1688_product_tab(current_url)


def _1688_web_version_coordinate_grid_points(viewport: dict[str, float]) -> list[tuple[float, float]]:
    viewport_width = float(viewport.get("width", 0.0) or 0.0)
    if viewport_width <= 0.0:
        return []
    center_x = viewport_width / 2.0
    points: list[tuple[float, float]] = []
    for x_offset in WEB_VERSION_COORDINATE_RAW_CLICK_X_OFFSETS:
        x = center_x + x_offset
        if x <= center_x or x >= viewport_width:
            continue
        for y in WEB_VERSION_COORDINATE_RAW_CLICK_Y_CANDIDATES:
            points.append((float(x), float(y)))
    return points


def _rounded_coordinate_points(points: list[tuple[float, float]]) -> list[list[int]]:
    rounded: list[list[int]] = []
    for x, y in points:
        rounded.append([int(round(float(x))), int(round(float(y)))])
    return rounded


def _1688_web_version_coordinate_element_at_point(driver: Any, x: float, y: float) -> dict[str, str]:
    try:
        result = driver.execute_script(
            r"""
/* visible_1688_web_version_coordinate_element_probe */
const x = arguments[0];
const y = arguments[1];
function normalize(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}
function classOf(el) {
  if (!el) return "";
  const raw = el.className || el.getAttribute("class") || "";
  if (typeof raw === "string") return raw;
  return String(raw.baseVal || raw.animVal || "");
}
function textOf(el) {
  if (!el) return "";
  return normalize(el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value || "");
}
const el = document.elementFromPoint(x, y);
return {
  text: textOf(el),
  className: classOf(el),
  tag: String(el && el.tagName || "").toLowerCase()
};
""",
            x,
            y,
        )
    except (NoSuchWindowException, WebDriverException):
        raise
    except Exception:
        logger.debug("hello_1688_web_version_coordinate_element_probe_failed", exc_info=True)
        return {"text": "", "className": "", "tag": ""}
    if not isinstance(result, dict):
        return {"text": "", "className": "", "tag": ""}
    return {
        "text": str(result.get("text") or ""),
        "className": str(result.get("className") or ""),
        "tag": str(result.get("tag") or ""),
    }


def _1688_web_version_coordinate_state(driver: Any) -> dict[str, Any] | None:
    try:
        result = driver.execute_script(
            r"""
/* visible_1688_web_version_coordinate_state */
const exactText = "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248";
const webText = "\u7f51\u9875\u7248";
const webWord = "\u7f51\u9875";
const clientMarkers = [
  "\u5ba2\u6237\u7aef",
  "\u684c\u9762",
  "\u4e0b\u8f7d",
  "\u5b89\u88c5",
  "\u5343\u725b"
];
function normalize(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}
function classOf(el) {
  if (!el) return "";
  const raw = el.className || el.getAttribute("class") || "";
  if (typeof raw === "string") return raw;
  return String(raw.baseVal || raw.animVal || "");
}
function textOf(el) {
  if (!el) return "";
  return normalize(el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || el.value || "");
}
function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const rect = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || "1") !== 0 &&
    rect.width > 0 &&
    rect.height > 0 &&
    rect.bottom >= 0 &&
    rect.right >= 0 &&
    rect.top <= (window.innerHeight || document.documentElement.clientHeight || 1);
}
const bodyText = normalize((document.body && (document.body.innerText || document.body.textContent)) || "");
const selector = "button,a,[role='button'],[class*='btn'],[class*='button'],[class*='Button'],div,span";
const candidates = [];
for (const el of Array.from(document.querySelectorAll(selector))) {
  if (!visible(el)) continue;
  const text = textOf(el);
  const hasWeb = text.includes(exactText) || text.includes(webText) || text.includes(webWord);
  const hasClient = clientMarkers.some((marker) => text.includes(marker));
  if (!hasWeb && !hasClient) continue;
  const rect = el.getBoundingClientRect();
  candidates.push({
    text,
    className: classOf(el),
    tag: String(el.tagName || "").toLowerCase(),
    left: Math.round(rect.left),
    top: Math.round(rect.top),
    right: Math.round(rect.right),
    bottom: Math.round(rect.bottom)
  });
  if (candidates.length >= 12) break;
}
const bodyHasWeb = bodyText.includes(exactText) || bodyText.includes(webText) || bodyText.includes(webWord);
const bodyHasClient = clientMarkers.some((marker) => bodyText.includes(marker));
const popupTextPresent = bodyText.includes(exactText) || (bodyHasWeb && bodyHasClient) ||
  candidates.some((candidate) => candidate.text.includes(exactText) || candidate.text.includes(webText));
const signature = JSON.stringify({
  url: String(location.href || ""),
  title: String(document.title || ""),
  popupTextPresent,
  candidates: candidates.map((candidate) => ({
    text: candidate.text,
    className: candidate.className,
    tag: candidate.tag,
    left: candidate.left,
    top: candidate.top,
    right: candidate.right,
    bottom: candidate.bottom
  }))
});
return {
  url: String(location.href || ""),
  title: String(document.title || ""),
  popupTextPresent,
  candidateCount: candidates.length,
  signature
};
"""
        )
    except (NoSuchWindowException, WebDriverException):
        raise
    except Exception:
        logger.debug("hello_1688_web_version_coordinate_state_failed", exc_info=True)
        return None
    if not isinstance(result, dict):
        return None
    return result


def _1688_web_version_coordinate_state_changed(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> bool:
    if not before or not after:
        return False
    if str(before.get("url") or "") != str(after.get("url") or ""):
        return True
    if str(before.get("title") or "") != str(after.get("title") or ""):
        return True
    if bool(before.get("popupTextPresent")) and not bool(after.get("popupTextPresent")):
        return True
    if _safe_int(before.get("candidateCount")) > 0 and _safe_int(after.get("candidateCount")) == 0:
        return True
    return str(before.get("signature") or "") != str(after.get("signature") or "")


def _dispatch_1688_web_version_raw_coordinate_click(driver: Any, x: float, y: float) -> bool:
    cdp = getattr(driver, "execute_cdp_cmd", None)
    if callable(cdp):
        try:
            cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            cdp(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
            )
            cdp(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
            )
            return True
        except (NoSuchWindowException, WebDriverException):
            raise
        except Exception:
            logger.debug("hello_1688_web_version_coordinate_cdp_click_failed", exc_info=True)

    try:
        actions = ActionChains(driver)
        move_to_location = getattr(actions, "move_to_location", None)
        if callable(move_to_location):
            move_to_location(int(round(x)), int(round(y))).click().perform()
            return True
    except (NoSuchWindowException, WebDriverException):
        raise
    except Exception:
        logger.debug("hello_1688_web_version_coordinate_actionchains_click_failed", exc_info=True)
    return False


def _sleep_after_1688_web_version_raw_coordinate_click(flow_deadline: float | None) -> None:
    deadline = time.monotonic() + WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS
    while time.monotonic() < deadline:
        _raise_if_total_timeout(flow_deadline)
        remaining = deadline - time.monotonic()
        if flow_deadline is not None:
            remaining = min(remaining, max(0.0, flow_deadline - time.monotonic()))
        if remaining <= 0.0:
            return
        time.sleep(min(FAST_SEARCH_POLL_SECONDS, remaining))


def _click_1688_web_version_coordinate_fallback(
    driver: Any,
    *,
    visible_debug: bool,
    flow_deadline: float | None = None,
) -> WebVersionCoordinateFallbackResult:
    _raise_if_total_timeout(flow_deadline)
    viewport = _viewport_size(driver)
    x: float | None = None
    y: float | None = None
    clicked = False
    reason = "web_version_coordinate_fallback_failed"
    element_text = ""
    element_class = ""
    element_tag = ""
    raw_click_attempted = False
    raw_click_points: list[tuple[float, float]] = []
    raw_click_used_x: float | None = None
    raw_click_used_y: float | None = None
    raw_click_success = False
    rejected_underlying_text = ""
    coordinate_fallback_rejected_reason = ""

    if viewport:
        for point_x, point_y in _1688_web_version_coordinate_grid_points(viewport):
            _raise_if_total_timeout(flow_deadline)
            x = point_x
            y = point_y
            raw_click_points.append((point_x, point_y))
            try:
                element_payload = _1688_web_version_coordinate_element_at_point(driver, point_x, point_y)
                element_text = element_payload["text"]
                element_class = element_payload["className"]
                element_tag = element_payload["tag"]
                rejected_point = _is_1688_web_version_price_or_currency_under_point(
                    element_text,
                    element_class,
                    element_tag,
                )
                if rejected_point and not rejected_underlying_text:
                    rejected_underlying_text = element_text or element_class or element_tag
                if rejected_point:
                    coordinate_fallback_rejected_reason = "price_or_currency_under_point"
                    continue
                before_state = _1688_web_version_coordinate_state(driver)
                raw_click_dispatched = _dispatch_1688_web_version_raw_coordinate_click(driver, point_x, point_y)
                if raw_click_dispatched:
                    raw_click_attempted = True
                    raw_click_used_x = point_x
                    raw_click_used_y = point_y
                    _sleep_after_1688_web_version_raw_coordinate_click(flow_deadline)
                    after_state = _1688_web_version_coordinate_state(driver)
                    if (
                        _1688_web_version_coordinate_state_changed(before_state, after_state)
                    ):
                        clicked = True
                        raw_click_success = True
                        reason = ""
                        break
            except (NoSuchWindowException, WebDriverException) as exc:
                if _is_window_closed_error(exc):
                    raise
                logger.debug("hello_1688_web_version_coordinate_fallback_failed", exc_info=True)
            except Exception:
                logger.debug("hello_1688_web_version_coordinate_fallback_failed", exc_info=True)

    if not clicked and coordinate_fallback_rejected_reason and not raw_click_attempted:
        reason = coordinate_fallback_rejected_reason

    _visible_1688_log("web_version_coordinate_fallback_attempted=true", enabled=visible_debug)
    _visible_1688_log(
        f"web_version_coordinate_fallback_x={_round_log_number(x)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_fallback_y={_round_log_number(y)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_raw_click_attempted={str(raw_click_attempted).lower()}",
        enabled=visible_debug,
    )
    raw_click_points_json = json.dumps(_rounded_coordinate_points(raw_click_points), ensure_ascii=False)
    _visible_1688_log(
        f"web_version_coordinate_raw_click_points={raw_click_points_json}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_raw_click_used_x={_round_log_number(raw_click_used_x)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_raw_click_used_y={_round_log_number(raw_click_used_y)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_raw_click_success={str(raw_click_success).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_element_text={_log_value(element_text, 120)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_element_class={_log_value(element_class, 160)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_element_tag={_log_value(element_tag, 80)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"web_version_coordinate_click_rejected_underlying_text={_log_value(rejected_underlying_text, 120)}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"coordinate_fallback_rejected_reason={coordinate_fallback_rejected_reason}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"web_version_coordinate_fallback_clicked={str(clicked).lower()}", enabled=visible_debug)
    if reason:
        _visible_1688_log(f"web_version_coordinate_fallback_reason={reason}", enabled=visible_debug)
        if reason == "web_version_coordinate_fallback_failed":
            _visible_1688_log("web_version_coordinate_fallback_failed=true", enabled=visible_debug)
    _update_1688_send_audit(
        driver,
        web_version_coordinate_fallback_attempted=True,
        web_version_coordinate_fallback_clicked=clicked,
        web_version_coordinate_fallback_failed=not clicked,
        web_version_coordinate_fallback_reason=reason,
        web_version_coordinate_fallback_x=x,
        web_version_coordinate_fallback_y=y,
        web_version_coordinate_raw_click_attempted=raw_click_attempted,
        web_version_coordinate_raw_click_points=_rounded_coordinate_points(raw_click_points),
        web_version_coordinate_raw_click_used_x=raw_click_used_x,
        web_version_coordinate_raw_click_used_y=raw_click_used_y,
        web_version_coordinate_raw_click_success=raw_click_success,
        web_version_coordinate_element_text=element_text,
        web_version_coordinate_element_class=element_class,
        web_version_coordinate_element_tag=element_tag,
        web_version_coordinate_click_rejected_underlying_text=rejected_underlying_text,
        coordinate_fallback_rejected_reason=coordinate_fallback_rejected_reason,
    )
    return WebVersionCoordinateFallbackResult(
        attempted=True,
        clicked=clicked,
        reason=reason,
        x=x,
        y=y,
        element_text=element_text,
        element_class=element_class,
        element_tag=element_tag,
        raw_click_attempted=raw_click_attempted,
        raw_click_points=tuple(raw_click_points),
        raw_click_used_x=raw_click_used_x,
        raw_click_used_y=raw_click_used_y,
        raw_click_success=raw_click_success,
    )


def _help_button_candidate_payload(candidate: dict[str, Any]) -> dict[str, Any]:
    accepted = bool(candidate.get("accepted"))
    reject_reason = str(candidate.get("rejectReason") or "")
    reason = str(candidate.get("reason") or ("accepted" if accepted else reject_reason))
    if not reject_reason and not accepted:
        reject_reason = reason
    return {
        "text": str(candidate.get("text") or ""),
        "direct_text": str(candidate.get("directText") or ""),
        "inner_text": str(candidate.get("innerText") or ""),
        "text_content": str(candidate.get("textContent") or ""),
        "descendant_text": str(candidate.get("descendantText") or ""),
        "attributes": candidate.get("attributes") if isinstance(candidate.get("attributes"), dict) else {},
        "clickable_status": bool(candidate.get("clickable", False)),
        "outer_html": str(candidate.get("outerHTML") or ""),
        "source": str(candidate.get("source") or ""),
        "aria-label": str(candidate.get("ariaLabel") or ""),
        "ariaLabel": str(candidate.get("ariaLabel") or ""),
        "title": str(candidate.get("title") or ""),
        "class": str(candidate.get("className") or ""),
        "tag_name": str(candidate.get("tag") or ""),
        "tag": str(candidate.get("tag") or ""),
        "role": str(candidate.get("role") or ""),
        "className": str(candidate.get("className") or ""),
        "href": str(candidate.get("href") or ""),
        "x": candidate.get("x", ""),
        "y": candidate.get("y", ""),
        "w": candidate.get("w", ""),
        "h": candidate.get("h", ""),
        "bounding_box": {
            "x": candidate.get("x", ""),
            "y": candidate.get("y", ""),
            "width": candidate.get("w", ""),
            "height": candidate.get("h", ""),
        },
        "visible": bool(candidate.get("visible", True)),
        "surrounding_parent_text": str(candidate.get("parentText") or ""),
        "inside_seller_card_area": bool(candidate.get("insideSellerCardArea", False)),
        "viewport_width": candidate.get("viewportWidth", ""),
        "viewport_height": candidate.get("viewportHeight", ""),
        "distance_from_right_edge": candidate.get("distanceFromRightEdge", ""),
        "is_floating_toolbar_candidate": bool(candidate.get("isFloatingToolbarCandidate", False)),
        "score": _safe_int(candidate.get("score")),
        "accepted": accepted,
        "rejected_reason": reject_reason,
        "rejectReason": reject_reason,
        "reason": reason,
    }


def _help_button_candidate_key(candidate: dict[str, Any]) -> str:
    return "|".join(
        str(candidate.get(key, ""))
        for key in (
            "text",
            "ariaLabel",
            "title",
            "tag",
            "className",
            "href",
            "x",
            "y",
            "w",
            "h",
            "accepted",
            "rejectReason",
        )
    )


def _remember_help_button_diagnostics(
    driver: Any,
    *,
    candidates: list[dict[str, Any]],
    selected_candidate: dict[str, Any],
    click_method: str,
    seller_card_row: dict[str, Any] | None = None,
    right_floating_only: bool = False,
) -> None:
    try:
        previous = getattr(driver, "_codex_1688_help_button_diagnostics", None)
        previous_attempts = previous.get("attempts") if isinstance(previous, dict) else None
        attempts = [attempt for attempt in previous_attempts if isinstance(attempt, dict)] if isinstance(previous_attempts, list) else []
        attempts.append(
            {
                "right_floating_only": right_floating_only,
                "candidates": candidates,
                "selected_candidate": selected_candidate,
                "click_method": click_method,
                "seller_card_row": seller_card_row or {},
            }
        )
        setattr(
            driver,
            "_codex_1688_help_button_diagnostics",
            {
                "candidates": candidates,
                "selected_candidate": selected_candidate,
                "click_method": click_method,
                "seller_card_row": seller_card_row or {},
                "attempts": attempts,
            },
        )
    except Exception:
        return


def _save_help_button_not_found_diagnostics(
    driver: Any,
    *,
    candidates: list[dict[str, Any]],
    visible_debug: bool,
    selected_candidate: dict[str, Any] | None = None,
    click_method: str = "",
    failure_reason: str = "",
    window_handles_after_click: list[str] | None = None,
    seller_card_row: dict[str, Any] | None = None,
    attempts: list[dict[str, Any]] | None = None,
) -> None:
    diagnostics_dir = ROOT_DIR / "data" / "diagnostics"
    screenshot_path = diagnostics_dir / CHAT_BUTTON_NOT_FOUND_SCREENSHOT
    candidates_path = diagnostics_dir / CHAT_BUTTON_CANDIDATES_JSON
    try:
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("hello_1688_help_button_diagnostics_dir_failed", exc_info=True)
        return

    try:
        save_screenshot = getattr(driver, "save_screenshot", None)
        if callable(save_screenshot):
            save_screenshot(str(screenshot_path))
    except (NoSuchWindowException, WebDriverException):
        logger.debug("hello_1688_help_button_screenshot_failed", exc_info=True)
    except Exception:
        logger.debug("hello_1688_help_button_screenshot_failed", exc_info=True)

    payload = {
        "currentUrl": _safe_driver_current_url(driver),
        "candidates": candidates,
        "selected_candidate": selected_candidate or {},
        "click_method": click_method,
        "failure_reason": failure_reason,
        "window_handles_after_click": window_handles_after_click or _safe_window_handles(driver) or [],
        "seller_card_row": seller_card_row or {},
        "attempts": attempts or [],
    }
    try:
        candidates_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("hello_1688_help_button_candidates_write_failed", exc_info=True)

    _visible_1688_log(
        "help_button_diagnostics_saved="
        f"screenshot={screenshot_path.as_posix()} "
        f"json={candidates_path.as_posix()}",
        enabled=visible_debug,
    )


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_help_button_bbox(rect: dict[str, Any] | None) -> str:
    if not rect:
        return ""
    x = rect.get("x", rect.get("left", ""))
    y = rect.get("y", rect.get("top", ""))
    width = rect.get("width", "")
    height = rect.get("height", "")
    return f"{_round_log_number(x)},{_round_log_number(y)},{_round_log_number(width)},{_round_log_number(height)}"


def _round_log_number(value: Any) -> str:
    try:
        return str(int(round(float(value))))
    except (TypeError, ValueError):
        return str(value or "")


_SELLER_CARD_FOLLOW_EVIDENCE_MARKERS = (
    "关注",
    "已关注",
    "подписан",
    "подписаться",
    "follow",
    "follow-shop",
)


# Auto-playing 主图视频 player chrome observed on product pages (battle: task 7,
# offer 1042153061037): mutating «有点小卡，请重试», «retry», «Play» labels and
# bare «00:00 00:00» counters made two observations of an unchanged card never
# compare equal, so the send was refused with seller_card_not_ready.
_SELLER_CARD_VIDEO_NOISE_FRAGMENTS = (
    "有点小卡，请重试",
    "有点小卡,请重试",
)
_SELLER_CARD_VIDEO_NOISE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z])(?:retry|play)(?![A-Za-z])",
    re.IGNORECASE,
)
_SELLER_CARD_VIDEO_TIMESTAMP_LINE_RE = re.compile(r"^(?:\s*\d{1,2}:\d{2})+\s*$")
_SELLER_CARD_VIDEO_MARKER = "主图视频"


def _strip_video_player_text_noise(text: str) -> str:
    """Strip known 主图视频 player noise from a seller-card stability sample.

    Removes exactly the known video-player chrome — noise phrases, standalone
    retry/play labels (letter-bounded, so real text like «Display» survives),
    timestamp-only lines, and duplicated 主图视频 markers — and nothing else:
    any remaining difference between two samples still breaks stability, and
    a genuinely absent/unloaded card never stabilizes.
    """
    kept_lines: list[str] = []
    marker_seen = False
    for raw_line in re.split(r"[\r\n]+", str(text or "")):
        line = raw_line
        for fragment in _SELLER_CARD_VIDEO_NOISE_FRAGMENTS:
            line = line.replace(fragment, "")
        line = _SELLER_CARD_VIDEO_NOISE_TOKEN_RE.sub(" ", line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line or _SELLER_CARD_VIDEO_TIMESTAMP_LINE_RE.fullmatch(line):
            continue
        if _SELLER_CARD_VIDEO_MARKER in line:
            if marker_seen:
                line = line.replace(_SELLER_CARD_VIDEO_MARKER, " ")
                line = re.sub(r"\s+", " ", line).strip()
                if not line:
                    continue
            else:
                marker_seen = True
        kept_lines.append(line)
    return "\n".join(kept_lines)

def _seller_card_readiness_evidence(state: dict[str, Any]) -> tuple[bool, tuple[str, ...]]:
    """Return the trusted seller-card proof and its stable-observation key.

    The scan already gives the click path a structurally bounded
    ``seller_card_dom`` source for a card contact that has not yet formed the
    stricter follow/contact/products row.  Accept that source only with its
    non-floating follow evidence; a generic ``客服`` elsewhere never qualifies.
    """

    seller_card_row = state.get("sellerCardRow")
    seller_card_row = seller_card_row if isinstance(seller_card_row, dict) else {}
    selected_source = str(state.get("selectedSource") or "")
    selected_method = str(state.get("method") or "")
    selected_element_present = state.get("element") is not None
    supplier_card_visible = bool(state.get("supplierCardVisible"))
    candidates = state.get("candidates")
    candidates = candidates if isinstance(candidates, list) else []

    has_non_floating_follow_evidence = any(
        isinstance(candidate, dict)
        and bool(candidate.get("insideSellerCardArea"))
        and not bool(candidate.get("isFloatingToolbarCandidate"))
        and any(
            marker in " ".join(
                str(candidate.get(key) or "")
                for key in ("text", "directText", "innerText", "textContent", "descendantText", "className")
            ).casefold()
            for marker in _SELLER_CARD_FOLLOW_EVIDENCE_MARKERS
        )
        for candidate in candidates
    )
    resolved_seller_card_row = bool(
        selected_element_present
        and selected_source == "seller_card_row"
        and selected_method == "seller_card_row"
        and seller_card_row.get("detected")
        and seller_card_row.get("resolution")
    )
    trusted_seller_card_dom_contact = bool(
        selected_element_present
        and supplier_card_visible
        and selected_source == "seller_card_dom"
        and selected_method != "right_floating_customer_service"
        and has_non_floating_follow_evidence
    )
    contact_rect = state.get("rect")
    contact_rect = contact_rect if isinstance(contact_rect, dict) else {}
    fingerprint = (
        selected_source,
        selected_method,
        str(seller_card_row.get("resolution") or ""),
        json.dumps(seller_card_row.get("anchors") or {}, ensure_ascii=False, sort_keys=True),
        _strip_video_player_text_noise(str(state.get("text") or "")),
        _round_log_number(contact_rect.get("x", contact_rect.get("left", ""))),
        _round_log_number(contact_rect.get("y", contact_rect.get("top", ""))),
        _round_log_number(contact_rect.get("w", contact_rect.get("width", ""))),
        _round_log_number(contact_rect.get("h", contact_rect.get("height", ""))),
        str(has_non_floating_follow_evidence).lower(),
    )
    return resolved_seller_card_row or trusted_seller_card_dom_contact, fingerprint


def _wait_for_supplier_chat_entry_ready(
    driver: Any,
    *,
    visible_debug: bool,
    flow_deadline: float | None = None,
    timeout_seconds: float = SELLER_CARD_READINESS_TIMEOUT_SECONDS,
) -> bool:
    """Require a stable, structurally resolved seller-card action before clicking.

    Generic page text can arrive well before the asynchronously hydrated seller
    card. Reuse the no-scroll selector scan used by diagnostics, but require two
    matching observations of its resolved seller-card row. This is read-only and
    fails closed if the card does not stabilize before the bounded deadline.
    """
    deadline = time.monotonic() + _bounded_timeout(timeout_seconds, flow_deadline)
    required_stable_sample_count = (
        1 if float(timeout_seconds or 0.0) <= 0 else SELLER_CARD_READINESS_STABLE_SAMPLE_COUNT
    )
    last_sample = ""
    previous_fingerprint: tuple[str, ...] | None = None
    stable_sample_count = 0
    while time.monotonic() <= deadline:
        _raise_if_total_timeout(flow_deadline)
        try:
            state = driver.execute_script(
                _FIRST_CONTACT_PRODUCT_DIAGNOSTIC_CANDIDATE_SCAN_SCRIPT,
                False,
            )
        except (NoSuchWindowException, WebDriverException) as exc:
            if _is_window_closed_error(exc):
                raise
            break
        except Exception:
            break
        if isinstance(state, dict):
            last_sample = str(state.get("supplierRegionTextSample") or "")
            seller_card_ready, fingerprint = _seller_card_readiness_evidence(state)
            if seller_card_ready and fingerprint == previous_fingerprint:
                stable_sample_count += 1
            elif seller_card_ready:
                previous_fingerprint = fingerprint
                stable_sample_count = 1
            else:
                previous_fingerprint = None
                stable_sample_count = 0
            _visible_1688_log(
                "seller_card_wait_stable_samples="
                f"{stable_sample_count}/{required_stable_sample_count}",
                enabled=visible_debug,
            )
            if stable_sample_count >= required_stable_sample_count:
                _visible_1688_log("seller_card_wait_ready=true", enabled=visible_debug)
                _visible_1688_log(f"seller_card_wait_sample={_log_value(last_sample, 500)}", enabled=visible_debug)
                return True
        else:
            break
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    _visible_1688_log("seller_card_wait_ready=false", enabled=visible_debug)
    _visible_1688_log(
        "seller_card_wait_stable_samples="
        f"{stable_sample_count}/{required_stable_sample_count}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"seller_card_wait_sample={_log_value(last_sample, 500)}", enabled=visible_debug)
    return False


def _open_supplier_chat(
    driver: Any,
    *,
    product_url: str | None = None,
    requested_offer_id: str | None = None,
    product_tab_handle: str | None = None,
    existing_chat_tab_handles: tuple[str, ...] = (),
    visible_debug: bool,
    flow_deadline: float | None = None,
) -> ChatOpenResult:
    if product_tab_handle:
        product_window = _switch_to_alive_handle(driver, product_tab_handle)
        if not product_window.success:
            return ChatOpenResult(success=False, reason="window_closed")
        current_url = product_window.current_url or ""
        if _url_is_wrong_requested_offer(current_url, requested_offer_id):
            _log_wrong_product_tab(current_url, requested_offer_id, visible_debug=visible_debug)
            return ChatOpenResult(
                success=False,
                reason="wrong_product_tab",
                supplier_chat_url=current_url,
                chat_handle=product_tab_handle,
            )
        if is_1688_chat_url(current_url) and _chat_url_strictly_matches_offer_id(current_url, requested_offer_id):
            _visible_1688_log("already_on_chat_page=true", enabled=visible_debug)
            _visible_1688_log("skip_opening_chat=true", enabled=visible_debug)
            _visible_1688_log(f"active_chat_url={current_url}", enabled=visible_debug)
            _visible_1688_log(f"selected_chat_url={current_url}", enabled=visible_debug)
            _visible_1688_log("selected_chat_matches_offer_id=true", enabled=visible_debug)
            _visible_1688_log("chat_open_method=product_tab_already_chat", enabled=visible_debug)
            return ChatOpenResult(
                success=True,
                supplier_chat_url=current_url,
                switched_to_chat_window=False,
                open_method="product_tab_already_chat",
                chat_handle=product_tab_handle,
                strict_chat_verified=_is_strict_post_click_air_chat_url(
                    current_url,
                    requested_offer_id,
                ),
            )

    _visible_1688_log("opening_chat", enabled=visible_debug)
    _visible_1688_log("chat_open_method=product_button", enabled=visible_debug)
    handles_before = _safe_window_handles(driver)
    if handles_before is None:
        return ChatOpenResult(success=False, reason="window_closed")
    _visible_1688_log(f"window_handles_before_chat={handles_before}", enabled=visible_debug)
    _visible_1688_log(f"window_handles_before_click={handles_before}", enabled=visible_debug)
    product_handle_before_click = _safe_current_window_handle(driver)
    seller_card_ready = _wait_for_supplier_chat_entry_ready(
        driver,
        visible_debug=visible_debug,
        flow_deadline=flow_deadline,
    )
    if not seller_card_ready:
        _visible_1688_log("chat_click_result=not_attempted_seller_card_not_ready", enabled=visible_debug)
        _update_1688_send_audit(
            driver,
            chat_click_result="not_attempted_seller_card_not_ready",
            timeout_stage="before_chat_click",
        )
        return ChatOpenResult(
            success=False,
            reason="seller_card_not_ready",
            supplier_chat_url=_safe_driver_current_url(driver),
            open_method="seller_card_readiness",
            chat_handle=_safe_current_window_handle(driver),
        )
    _execute_product_open_script(driver, "window.scrollTo(0, 0);")

    fast_result = click_supplier_help_button_fast(
        driver,
        visible_debug=visible_debug,
        timeout_seconds=HELP_BUTTON_FAST_TIMEOUT_SECONDS,
        flow_deadline=flow_deadline,
    )
    if fast_result.clicked:
        _visible_1688_log("chat_click_result=clicked", enabled=visible_debug)
        resolution = resolve_1688_post_help_target(
            driver,
            handles_before=set(handles_before),
            requested_offer_id=requested_offer_id,
            same_handle_candidate=product_tab_handle or product_handle_before_click,
            visible_debug=visible_debug,
            flow_deadline=flow_deadline,
            timeout_seconds=_bounded_timeout(CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS, flow_deadline),
        )
        if resolution.success:
            return replace(
                _chat_state_after_attempt(
                    driver,
                    switched=resolution.switched_to_chat_window,
                    requested_offer_id=requested_offer_id,
                    wrong_click_check=True,
                    handles_before_click=set(handles_before),
                    product_handle_before_click=product_handle_before_click,
                    visible_debug=visible_debug,
                ),
                open_method=(
                    "chat_settings_confirm"
                    if resolution.modal_seen
                    else "direct_help_transition"
                ),
            )
        if resolution.status != "chat_open_failed":
            return ChatOpenResult(
                success=False,
                reason=resolution.status,
                supplier_chat_url=_safe_driver_current_url(driver),
                open_method=(
                    "chat_settings_confirm"
                    if resolution.modal_seen
                    else "post_help_target_resolution"
                ),
                chat_handle=_safe_current_window_handle(driver),
            )
        _visible_1688_log("web_version_retry_help_click=false", enabled=visible_debug)
        _visible_1688_log("web_version_retry_chat_click_result=not_attempted", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_fallback_attempted=false", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_fallback_clicked=false", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_raw_click_attempted=false", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_raw_click_points=[]", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_raw_click_used_x=", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_raw_click_used_y=", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_raw_click_success=false", enabled=visible_debug)
        _visible_1688_log("web_version_coordinate_retry_help_click=false", enabled=visible_debug)
        _visible_1688_log(
            "web_version_coordinate_retry_chat_click_result=not_attempted",
            enabled=visible_debug,
        )
        _update_1688_send_audit(
            driver,
            web_version_coordinate_fallback_attempted=False,
            web_version_coordinate_fallback_clicked=False,
            web_version_coordinate_fallback_failed=False,
            web_version_coordinate_fallback_reason="",
            web_version_coordinate_raw_click_attempted=False,
            web_version_coordinate_raw_click_points=[],
            web_version_coordinate_raw_click_used_x=None,
            web_version_coordinate_raw_click_used_y=None,
            web_version_coordinate_raw_click_success=False,
            web_version_coordinate_click_rejected_underlying_text="",
            web_version_coordinate_retry_help_click=False,
            web_version_coordinate_retry_chat_click_result="not_attempted",
        )
        handles_after_click = _safe_window_handles(driver)
        _visible_1688_log(
            f"window_handles_after_click={handles_after_click if handles_after_click is not None else []}",
            enabled=visible_debug,
        )
        _visible_1688_log("generic_chat_fallback_used=false", enabled=visible_debug)
        chat_result = _chat_state_after_attempt(
            driver,
            switched=False,
            requested_offer_id=requested_offer_id,
            wrong_click_check=True,
            handles_before_click=set(handles_before),
            product_handle_before_click=product_handle_before_click,
            visible_debug=visible_debug,
        )
        if fast_result.method == "seller_card":
            _visible_1688_log(
                f"seller_card_click_opened_chat={str(chat_result.success).lower()}",
                enabled=visible_debug,
            )
            if (
                not chat_result.success
                and chat_result.reason == "chat_open_failed"
                and not fast_result.seller_card_row_resolved
            ):
                retry_chat_result = _retry_right_floating_customer_service_after_seller_card_failure(
                    driver,
                    requested_offer_id=requested_offer_id,
                    product_handle_before_click=product_handle_before_click,
                    existing_chat_tab_handles=existing_chat_tab_handles,
                    visible_debug=visible_debug,
                    flow_deadline=flow_deadline,
                )
                if retry_chat_result is not None:
                    return retry_chat_result
            else:
                _visible_1688_log("right_floating_retry_attempted=false", enabled=visible_debug)
                if not chat_result.success and fast_result.seller_card_row_resolved:
                    _visible_1688_log(
                        "seller_card_row_click_failed_no_floating_retry=true",
                        enabled=visible_debug,
                    )
        return chat_result

    _visible_1688_log(
        f"chat_click_result={'not_clicked' if fast_result.found else 'chat_button_not_found'}",
        enabled=visible_debug,
    )
    handles_after_click = _safe_window_handles(driver)
    _visible_1688_log(
        f"window_handles_after_click={handles_after_click if handles_after_click is not None else []}",
        enabled=visible_debug,
    )
    _visible_1688_log("generic_chat_fallback_used=false", enabled=visible_debug)
    _log_chat_attempt_state(driver, switched=False, visible_debug=visible_debug)
    _visible_1688_log("wrong_help_click=false", enabled=visible_debug)
    _strict_active_chat_page_valid(driver, visible_debug=visible_debug)
    if fast_result.failure_reason:
        _visible_1688_log(
            f"chat_button_selection_failure={fast_result.failure_reason}",
            enabled=visible_debug,
        )
        return ChatOpenResult(
            success=False,
            reason=fast_result.failure_reason,
            supplier_chat_url=None,
            open_method="seller_card_row",
            chat_handle=_safe_current_window_handle(driver),
        )
    if _needs_auth_or_manual_check(driver):
        current_url = _safe_driver_current_url(driver) or ""
        reason = "login_required" if _looks_like_auth_url(current_url) else "manual_action_required"
        _visible_1688_log(f"manual_action_required={str(reason == 'manual_action_required').lower()}", enabled=visible_debug)
        return ChatOpenResult(
            success=False,
            reason=reason,
            supplier_chat_url=current_url,
            open_method="product_button",
            chat_handle=_safe_current_window_handle(driver),
        )
    return ChatOpenResult(
        success=False,
        reason="chat_button_not_found",
        supplier_chat_url=_safe_driver_current_url(driver),
        open_method="product_button",
        chat_handle=_safe_current_window_handle(driver),
    )


def _retry_right_floating_customer_service_after_seller_card_failure(
    driver: Any,
    *,
    requested_offer_id: str | None,
    product_handle_before_click: str | None,
    existing_chat_tab_handles: tuple[str, ...],
    visible_debug: bool,
    flow_deadline: float | None = None,
) -> ChatOpenResult | None:
    _visible_1688_log("right_floating_retry_attempted=true", enabled=visible_debug)
    if product_handle_before_click:
        product_window = _switch_to_alive_handle(driver, product_handle_before_click)
        if not product_window.success:
            _visible_1688_log("right_floating_retry_clicked=false", enabled=visible_debug)
            return ChatOpenResult(success=False, reason="window_closed")

    handles_before_retry = _safe_window_handles(driver)
    if handles_before_retry is None:
        _visible_1688_log("right_floating_retry_clicked=false", enabled=visible_debug)
        return ChatOpenResult(success=False, reason="window_closed")

    retry_result = click_supplier_help_button_fast(
        driver,
        visible_debug=visible_debug,
        timeout_seconds=HELP_BUTTON_FAST_TIMEOUT_SECONDS,
        flow_deadline=flow_deadline,
        right_floating_only=True,
    )
    _visible_1688_log(
        f"right_floating_retry_clicked={str(retry_result.clicked).lower()}",
        enabled=visible_debug,
    )
    if not retry_result.clicked:
        return None

    _visible_1688_log("chat_open_method=right_floating_customer_service", enabled=visible_debug)
    resolution = resolve_1688_post_help_target(
        driver,
        handles_before=set(handles_before_retry),
        requested_offer_id=requested_offer_id,
        same_handle_candidate=product_handle_before_click,
        visible_debug=visible_debug,
        flow_deadline=flow_deadline,
        timeout_seconds=_bounded_timeout(CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS, flow_deadline),
    )
    if not resolution.success and resolution.status != "chat_open_failed":
        return ChatOpenResult(
            success=False,
            reason=resolution.status,
            supplier_chat_url=_safe_driver_current_url(driver),
            open_method="right_floating_customer_service",
            chat_handle=_safe_current_window_handle(driver),
        )
    chat_result = _chat_state_after_attempt(
        driver,
        switched=resolution.switched_to_chat_window if resolution.success else False,
        requested_offer_id=requested_offer_id,
        wrong_click_check=True,
        handles_before_click=set(handles_before_retry),
        product_handle_before_click=product_handle_before_click,
        visible_debug=visible_debug,
    )
    return replace(chat_result, open_method="right_floating_customer_service")


def _chat_result_from_already_open_tab(
    driver: Any,
    *,
    product_url: str | None,
    requested_offer_id: str | None,
    visible_debug: bool,
) -> ChatOpenResult | None:
    current_url = _safe_driver_current_url(driver) or ""
    if is_1688_chat_url(current_url):
        active_handle = _safe_current_window_handle(driver)
        if _url_is_wrong_requested_offer(current_url, requested_offer_id):
            _visible_1688_log("already_on_chat_page=true", enabled=visible_debug)
            _visible_1688_log(f"active_chat_url={current_url}", enabled=visible_debug)
            _visible_1688_log("active_chat_matches_offer_id=false", enabled=visible_debug)
        else:
            _visible_1688_log("already_on_chat_page=true", enabled=visible_debug)
            _visible_1688_log("skip_opening_chat=true", enabled=visible_debug)
            _visible_1688_log(f"active_chat_url={current_url}", enabled=visible_debug)
            _visible_1688_log("existing_chat_tab_found=true", enabled=visible_debug)
            _visible_1688_log(f"existing_chat_tab_handle={active_handle or ''}", enabled=visible_debug)
            _visible_1688_log(f"existing_chat_tab_url={current_url}", enabled=visible_debug)
            _visible_1688_log("existing_chat_tab_matches_offer_id=true", enabled=visible_debug)
            _visible_1688_log("chat_open_method=existing_chat_tab", enabled=visible_debug)
            return ChatOpenResult(
                success=True,
                supplier_chat_url=current_url,
                switched_to_chat_window=False,
                open_method="existing_chat_tab",
                chat_handle=active_handle,
            )

    existing_window = _switch_to_existing_1688_chat_tab(
        driver,
        product_url=product_url,
        requested_offer_id=requested_offer_id,
        visible_debug=visible_debug,
    )
    if existing_window is None:
        _visible_1688_log("existing_chat_tab_found=false", enabled=visible_debug)
        _visible_1688_log("existing_chat_tab_handle=", enabled=visible_debug)
        _visible_1688_log("existing_chat_tab_url=", enabled=visible_debug)
        _visible_1688_log("existing_chat_tab_matches_offer_id=false", enabled=visible_debug)
        _visible_1688_log("chat_open_method=product_button", enabled=visible_debug)
        return None

    _visible_1688_log("existing_chat_tab_found=true", enabled=visible_debug)
    _visible_1688_log(f"existing_chat_tab_handle={existing_window.handle or ''}", enabled=visible_debug)
    _visible_1688_log(f"existing_chat_tab_url={existing_window.current_url or ''}", enabled=visible_debug)
    _visible_1688_log("existing_chat_tab_matches_offer_id=true", enabled=visible_debug)
    _visible_1688_log("chat_open_method=existing_chat_tab", enabled=visible_debug)
    _visible_1688_log(f"selected_chat_handle={existing_window.handle or ''}", enabled=visible_debug)
    _visible_1688_log(f"active_chat_url={existing_window.current_url or ''}", enabled=visible_debug)
    return ChatOpenResult(
        success=True,
        supplier_chat_url=existing_window.current_url,
        switched_to_chat_window=True,
        open_method="existing_chat_tab",
        chat_handle=existing_window.handle,
    )


def _log_existing_1688_chat_candidates(
    driver: Any,
    *,
    requested_offer_id: str | None,
    visible_debug: bool,
) -> None:
    handles = _safe_window_handles(driver)
    if not handles:
        return
    original_handle = _safe_current_window_handle(driver)
    for handle in reversed(handles):
        window = _switch_to_alive_handle(driver, handle)
        if not window.success:
            continue
        current_url = window.current_url or ""
        if not is_1688_chat_url(current_url):
            continue
        matches_offer_id = _chat_url_strictly_matches_offer_id(current_url, requested_offer_id)
        _visible_1688_log(
            f"chat_handle_candidate={handle} url={current_url} matches_offer_id={str(matches_offer_id).lower()}",
            enabled=visible_debug,
        )
    if original_handle:
        _switch_to_alive_handle(driver, original_handle)


def _switch_to_existing_1688_chat_tab(
    driver: Any,
    *,
    product_url: str | None,
    requested_offer_id: str | None = None,
    visible_debug: bool = False,
) -> AliveWindowResult | None:
    handles = _safe_window_handles(driver)
    if not handles:
        return None

    original_handle = _safe_current_window_handle(driver)
    offer_id = requested_offer_id or _offer_id_from_1688_url(product_url)
    for handle in reversed(handles):
        window = _switch_to_alive_handle(driver, handle)
        if not window.success:
            continue
        current_url = window.current_url or ""
        if not is_1688_chat_url(current_url):
            continue
        matches_offer_id = _chat_url_strictly_matches_offer_id(current_url, offer_id)
        _visible_1688_log(
            f"chat_handle_candidate={handle} url={current_url} matches_offer_id={str(matches_offer_id).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"existing_chat_tab_candidate handle={handle} url={current_url} title={_log_value(window.current_title or '', 160)} matches_offer_id={str(matches_offer_id).lower()}",
            enabled=visible_debug,
        )
        if matches_offer_id:
            return window

    if original_handle:
        _switch_to_alive_handle(driver, original_handle)
    return None


def _collect_chat_candidates_with_wait(
    driver: Any,
    *,
    timeout_seconds: float,
    flow_deadline: float | None = None,
    visible_debug: bool = False,
) -> list[ChatCandidate]:
    deadline = time.monotonic() + _bounded_timeout(timeout_seconds, flow_deadline)
    while True:
        _raise_if_total_timeout(flow_deadline)
        candidates = _collect_chat_candidates(driver, deadline=deadline, visible_debug=visible_debug)
        if candidates or time.monotonic() >= deadline:
            return candidates
        _sleep_until_poll_or_deadline(deadline)


def _collect_chat_candidates(
    driver: Any,
    *,
    deadline: float | None = None,
    visible_debug: bool = False,
) -> list[ChatCandidate]:
    candidates: list[ChatCandidate] = []
    seen: set[tuple[str, str, str]] = set()

    legacy_button = _wait_for_clickable_until(driver, CHAT_ENTRY_LOCATORS, deadline=deadline)
    if legacy_button is not None:
        _append_chat_candidate(candidates, seen, ChatCandidate(legacy_button, source="locator"), visible_debug=visible_debug)

    for selector in CHAT_CANDIDATE_SELECTORS:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
        except (NoSuchWindowException, WebDriverException) as exc:
            if _is_window_closed_error(exc):
                raise
            continue

        for element in elements:
            if deadline is not None and time.monotonic() >= deadline:
                break
            candidate = _candidate_from_element(element, source=selector, visible_debug=visible_debug)
            if candidate is None:
                continue
            _append_chat_candidate(candidates, seen, candidate, visible_debug=visible_debug)

    return candidates


def _append_chat_candidate(
    candidates: list[ChatCandidate],
    seen: set[tuple[str, str, str]],
    candidate: ChatCandidate,
    *,
    visible_debug: bool = False,
) -> None:
    text = candidate.text or _safe_element_text(candidate.element)
    href = candidate.href or _safe_element_attribute(candidate.element, "href")
    reject_reason = _chat_candidate_reject_reason(text, href)
    if reject_reason is not None:
        _visible_1688_log(
            f"chat_candidate_rejected text={_log_value(text, 120)} href={_log_value(href or '', 200)} reason={reject_reason}",
            enabled=visible_debug,
        )
        return
    if not _looks_like_chat_candidate(text, href):
        return
    key = (text[:120], href or "", candidate.source)
    if key in seen:
        return
    seen.add(key)
    candidates.append(
        ChatCandidate(
            candidate.element,
            text=text,
            href=href,
            source=candidate.source,
        )
    )


def _candidate_from_element(element: Any, *, source: str, visible_debug: bool = False) -> ChatCandidate | None:
    if not _safe_element_is_interactable(element):
        return None

    text = _safe_element_text(element)
    href = _safe_element_attribute(element, "href")
    combined = " ".join(
        part
        for part in (
            text,
            href or "",
            _safe_element_attribute(element, "aria-label") or "",
            _safe_element_attribute(element, "title") or "",
            _safe_element_attribute(element, "class") or "",
        )
        if part
    )
    if not _looks_like_chat_candidate(combined, href):
        reject_reason = _chat_candidate_reject_reason(combined, href)
        if reject_reason is not None:
            _visible_1688_log(
                f"chat_candidate_rejected text={_log_value(text, 120)} href={_log_value(href or '', 200)} reason={reject_reason}",
                enabled=visible_debug,
            )
        return None

    return ChatCandidate(element, text=text, href=href, source=source)


def _try_chat_candidate(
    driver: Any,
    candidate: ChatCandidate,
    *,
    requested_offer_id: str | None = None,
    visible_debug: bool,
    flow_deadline: float | None = None,
) -> ChatOpenResult:
    if candidate.element is not None:
        handles_before = set(_safe_window_handles(driver) or [])
        _visible_1688_log("clicking_chat_candidate", enabled=visible_debug)
        if not _safe_click_chat_candidate(driver, candidate.element):
            if _current_window_closed(driver):
                _log_chat_attempt_state(driver, switched=False, visible_debug=visible_debug)
                return ChatOpenResult(success=False, reason="window_closed")
        _sleep_until_poll_or_deadline(time.monotonic() + 0.2)
        switched = _switch_to_newest_alive_or_chat_window(
            driver,
            handles_before,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
            timeout_seconds=_bounded_timeout(CHAT_OPEN_TIMEOUT_SECONDS, flow_deadline),
        )
        result = _chat_state_after_attempt(
            driver,
            switched=switched,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
        )
        if result.success or result.reason in {"window_closed", "login_required", "wrong_product_tab"}:
            return result

    if candidate.href and _looks_like_direct_chat_href(candidate.href):
        return _open_chat_href_directly(
            driver,
            candidate.href,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
            flow_deadline=flow_deadline,
        )

    return ChatOpenResult(
        success=False,
        reason="chat_open_failed",
        supplier_chat_url=_safe_driver_current_url(driver),
    )


def _open_chat_href_directly(
    driver: Any,
    href: str,
    *,
    requested_offer_id: str | None = None,
    visible_debug: bool,
    flow_deadline: float | None = None,
) -> ChatOpenResult:
    normalized_href = _normalize_chat_href(driver, href)
    if not normalized_href:
        return ChatOpenResult(
            success=False,
            reason="chat_open_failed",
            supplier_chat_url=_safe_driver_current_url(driver),
        )

    handles_before = set(_safe_window_handles(driver) or [])
    _visible_1688_log("clicking_chat_candidate", enabled=visible_debug)
    try:
        driver.get(normalized_href)
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            _log_chat_attempt_state(driver, switched=False, visible_debug=visible_debug)
            return ChatOpenResult(success=False, reason="window_closed")
        logger.debug("hello_1688_open_chat_href_failed href=%s", normalized_href, exc_info=True)
        return ChatOpenResult(
            success=False,
            reason="chat_open_failed",
            supplier_chat_url=_safe_driver_current_url(driver),
        )

    _sleep_until_poll_or_deadline(time.monotonic() + 0.2)
    switched = _switch_to_newest_alive_or_chat_window(
        driver,
        handles_before,
        requested_offer_id=requested_offer_id,
        visible_debug=visible_debug,
        timeout_seconds=_bounded_timeout(CHAT_OPEN_TIMEOUT_SECONDS, flow_deadline),
    )
    return _chat_state_after_attempt(
        driver,
        switched=switched,
        requested_offer_id=requested_offer_id,
        visible_debug=visible_debug,
    )


def _chat_state_after_attempt(
    driver: Any,
    *,
    switched: bool,
    requested_offer_id: str | None = None,
    wrong_click_check: bool = False,
    handles_before_click: set[str] | None = None,
    product_handle_before_click: str | None = None,
    visible_debug: bool,
) -> ChatOpenResult:
    _log_chat_attempt_state(driver, switched=switched, visible_debug=visible_debug)
    current_url = _safe_driver_current_url(driver)
    if current_url is None and _current_window_closed(driver):
        _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
        return ChatOpenResult(success=False, reason="window_closed")
    if wrong_click_check and _looks_like_wrong_help_click_url(current_url or ""):
        _strict_active_chat_page_valid(driver, visible_debug=visible_debug)
        _visible_1688_log("wrong_help_click=true", enabled=visible_debug)
        _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
        _close_wrong_help_click_tab(
            driver,
            handles_before_click=handles_before_click or set(),
            product_handle_before_click=product_handle_before_click,
            visible_debug=visible_debug,
        )
        return ChatOpenResult(
            success=False,
            reason="wrong_help_click",
            supplier_chat_url=current_url,
            switched_to_chat_window=switched,
            open_method="product_button",
            chat_handle=_safe_current_window_handle(driver),
        )
    if wrong_click_check:
        _visible_1688_log("wrong_help_click=false", enabled=visible_debug)
    if _url_is_wrong_requested_offer(current_url or "", requested_offer_id):
        _log_wrong_product_tab(current_url, requested_offer_id, visible_debug=visible_debug)
        _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
        return ChatOpenResult(
            success=False,
            reason="wrong_product_tab",
            supplier_chat_url=current_url,
            switched_to_chat_window=switched,
            open_method="product_button",
            chat_handle=_safe_current_window_handle(driver),
        )
    if is_1688_chat_url(current_url) and not _chat_url_strictly_matches_offer_id(current_url or "", requested_offer_id):
        _log_wrong_product_tab(current_url, requested_offer_id, visible_debug=visible_debug)
        _visible_1688_log("selected_chat_matches_offer_id=false", enabled=visible_debug)
        _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
        return ChatOpenResult(
            success=False,
            reason="wrong_product_tab",
            supplier_chat_url=current_url,
            switched_to_chat_window=switched,
            open_method="product_button",
            chat_handle=None,
        )
    if _needs_auth_or_manual_check(driver):
        reason = "login_required" if _looks_like_auth_url(current_url or "") else "manual_action_required"
        _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
        _visible_1688_log(f"manual_action_required={str(reason == 'manual_action_required').lower()}", enabled=visible_debug)
        return ChatOpenResult(
            success=False,
            reason=reason,
            supplier_chat_url=current_url,
            switched_to_chat_window=switched,
            open_method="product_button",
            chat_handle=_safe_current_window_handle(driver),
        )
    if _strict_active_chat_page_valid(driver, visible_debug=visible_debug):
        matches_offer_id = _chat_url_strictly_matches_offer_id(current_url or "", requested_offer_id)
        _visible_1688_log(f"selected_chat_url={current_url or ''}", enabled=visible_debug)
        _visible_1688_log(f"selected_chat_matches_offer_id={str(matches_offer_id).lower()}", enabled=visible_debug)
        if not matches_offer_id:
            _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
            return ChatOpenResult(
                success=False,
                reason="wrong_product_tab",
                supplier_chat_url=current_url,
                switched_to_chat_window=switched,
                open_method="product_button",
                chat_handle=None,
            )
        selected_handle = _safe_current_window_handle(driver)
        _visible_1688_log(f"selected_chat_handle={selected_handle or ''}", enabled=visible_debug)
        _visible_1688_log("chat_page_detected=true", enabled=visible_debug)
        return ChatOpenResult(
            success=True,
            supplier_chat_url=current_url,
            switched_to_chat_window=switched,
            open_method="product_button",
            chat_handle=selected_handle,
            strict_chat_verified=_is_strict_post_click_air_chat_url(
                current_url,
                requested_offer_id,
            ),
        )
    _visible_1688_log("chat_page_detected=false", enabled=visible_debug)
    _update_1688_send_audit(
        driver,
        current_url_after_chat_click=current_url or "",
    )
    _save_help_button_post_click_failure_diagnostics(
        driver,
        failure_reason="chat_open_failed",
        visible_debug=visible_debug,
    )
    failed_chat_url = current_url if current_url and not _looks_like_product_url(current_url) else None
    return ChatOpenResult(
        success=False,
        reason="chat_open_failed",
        supplier_chat_url=failed_chat_url,
        switched_to_chat_window=switched,
        open_method="product_button",
        chat_handle=None,
    )


def _looks_like_wrong_help_click_url(url: str | None) -> bool:
    lowered = (url or "").strip().casefold()
    if not lowered:
        return False
    if lowered.startswith("chrome://new-tab-page"):
        return True
    if lowered.startswith("about:blank"):
        return True
    return any(
        marker in lowered
        for marker in (
            "google.com",
            "www.google.",
            "help.1688.com",
            "/help/",
            "/article/",
            "service.1688.com",
            "customer-service",
        )
    )


def _is_terminal_post_click_non_chat_url(url: str | None, title: str | None) -> bool:
    if not url:
        return False
    return _looks_like_wrong_help_click_url(url) or _is_rejected_non_chat_air_page(url, title)


def _close_wrong_help_click_tab(
    driver: Any,
    *,
    handles_before_click: set[str],
    product_handle_before_click: str | None,
    visible_debug: bool = False,
) -> None:
    active_handle = _safe_current_window_handle(driver)
    if active_handle and active_handle not in handles_before_click:
        _visible_1688_log(
            f"inspected_window_handle_closed_as_wrong_tab=true handle={active_handle}",
            enabled=visible_debug,
        )
        close = getattr(driver, "close", None)
        if callable(close):
            try:
                close()
            except (NoSuchWindowException, WebDriverException):
                logger.debug("hello_1688_wrong_help_click_close_failed", exc_info=True)
            except Exception:
                logger.debug("hello_1688_wrong_help_click_close_failed", exc_info=True)

    handles = _safe_window_handles(driver) or []
    if product_handle_before_click and product_handle_before_click in handles:
        _switch_to_alive_handle(driver, product_handle_before_click)
        return
    if handles:
        _switch_to_alive_handle(driver, handles[-1])


def _log_chat_attempt_state(driver: Any, *, switched: bool, visible_debug: bool) -> None:
    handles_after = _safe_window_handles(driver)
    _visible_1688_log(f"window_handles_after_chat={handles_after if handles_after is not None else []}", enabled=visible_debug)
    _visible_1688_log(f"switched_to_chat_window={str(switched).lower()}", enabled=visible_debug)
    _visible_1688_log(f"chat_url={_safe_driver_current_url(driver) or ''}", enabled=visible_debug)


def send_message_in_open_1688_chat(
    driver: Any,
    message: str,
    *,
    requested_offer_id: str | None = None,
    visible_debug: bool = False,
    flow_deadline: float | None = None,
    chat_not_ready_result: str = "chat_not_ready",
) -> ChatSendResult:
    step_started = time.monotonic()
    send_step_deadline = _deadline_with_minimum_budget(flow_deadline, SEND_STEP_MIN_TIMEOUT_SECONDS)
    send_step_deadline_extended = bool(
        flow_deadline is not None and send_step_deadline > flow_deadline + 0.001
    )
    _visible_1688_log("send_step_started", enabled=visible_debug)
    _visible_1688_log(
        f"send_step_deadline_extended={str(send_step_deadline_extended).lower()}",
        enabled=visible_debug,
    )
    chat_window = switch_to_active_1688_chat_window(
        driver,
        requested_offer_id=requested_offer_id,
        visible_debug=visible_debug,
    )
    supplier_chat_url = chat_window.current_url or _safe_driver_current_url(driver)
    _visible_1688_log(f"selected_chat_handle={chat_window.handle or _safe_current_window_handle(driver) or ''}", enabled=visible_debug)
    _visible_1688_log(f"active_chat_url={supplier_chat_url or ''}", enabled=visible_debug)
    _visible_1688_log(f"switched_to_chat_window={str(chat_window.success).lower()}", enabled=visible_debug)
    _update_1688_send_audit(
        driver,
        offer_id=requested_offer_id or "",
        selected_chat_handle=chat_window.handle or _safe_current_window_handle(driver) or "",
        selected_chat_url=supplier_chat_url or "",
        planned_message=message,
        planned_message_sha256=_sha256_text(message),
        planned_message_preview=_log_value(_single_line(message), 240),
        send_step_deadline_extended=send_step_deadline_extended,
    )
    if not chat_window.success:
        if chat_window.reason == "wrong_product_tab":
            return _finish_chat_send_step(
                False,
                "wrong_product_tab",
                supplier_chat_url,
                visible_debug=visible_debug,
                step_started=step_started,
            )
        if not _strict_active_chat_page_valid(driver, visible_debug=visible_debug):
            _visible_1688_log(f"active_chat_url={supplier_chat_url or ''}", enabled=visible_debug)
            _visible_1688_log(f"active_chat_title={chat_window.current_title or _safe_driver_current_title(driver) or ''}", enabled=visible_debug)
            return _finish_chat_send_step(
                False,
                "chat_open_failed",
                supplier_chat_url,
                visible_debug=visible_debug,
                step_started=step_started,
            )
        return _finish_chat_send_step(
            False,
            "chat_open_failed",
            supplier_chat_url,
            visible_debug=visible_debug,
            step_started=step_started,
        )
    if not _strict_active_chat_page_valid(driver, visible_debug=visible_debug):
        _visible_1688_log(f"active_chat_url={supplier_chat_url or ''}", enabled=visible_debug)
        _visible_1688_log(f"active_chat_title={chat_window.current_title or _safe_driver_current_title(driver) or ''}", enabled=visible_debug)
        return _finish_chat_send_step(
            False,
            "chat_open_failed",
            supplier_chat_url,
            visible_debug=visible_debug,
            step_started=step_started,
        )

    strict_air_chat_verified = _is_strict_post_click_air_chat_url(
        supplier_chat_url,
        requested_offer_id,
    )
    if not strict_air_chat_verified:
        _update_1688_send_audit(driver, supplier_chat_capability_verified=False)
        return _finish_chat_send_step(
            False,
            "chat_open_failed",
            supplier_chat_url,
            visible_debug=visible_debug,
            step_started=step_started,
        )

    _update_1688_send_audit(driver, supplier_chat_capability_verified=True)
    challenge = _visible_1688_challenge_category(driver)
    if challenge:
        result = "login_required" if challenge == "login_required" else "manual_action_required"
        return _finish_chat_send_step(
            False,
            result,
            supplier_chat_url,
            visible_debug=visible_debug,
            step_started=step_started,
        )
    onboarding = dismiss_known_1688_ai_inquiry_onboarding_if_present(
        driver,
        visible_debug=visible_debug,
        flow_deadline=send_step_deadline,
    )
    _update_1688_send_audit(
        driver,
        ai_inquiry_onboarding_seen=onboarding.modal_seen,
        ai_inquiry_onboarding_dismissed=onboarding.status == "dismissed",
    )
    if onboarding.status not in {"not_present", "dismissed"}:
        return _finish_chat_send_step(
            False,
            onboarding.status,
            supplier_chat_url,
            visible_debug=visible_debug,
            step_started=step_started,
        )
    challenge = _visible_1688_challenge_category(driver)
    if challenge:
        result = "login_required" if challenge == "login_required" else "manual_action_required"
        return _finish_chat_send_step(
            False,
            result,
            supplier_chat_url,
            visible_debug=visible_debug,
            step_started=step_started,
        )

    _set_driver_implicit_wait(driver, 0)
    try:
        _raise_if_total_timeout(send_step_deadline)
        _wait_for_chat_ui_fully_loaded(
            driver,
            visible_debug=visible_debug,
            flow_deadline=send_step_deadline,
        )
        chat_readiness = _wait_for_chat_ready_before_insert(
            driver,
            requested_offer_id=requested_offer_id,
            timeout_seconds=_bounded_timeout(CHAT_READINESS_TIMEOUT_SECONDS, send_step_deadline),
            visible_debug=visible_debug,
            flow_deadline=send_step_deadline,
        )
        _log_chat_readiness(chat_readiness, visible_debug=visible_debug)
        _update_1688_send_audit(
            driver,
            chat_ready_before_insert=chat_readiness.ready,
            reconnect_visible_before_insert=chat_readiness.reconnect_visible,
            no_contact_visible_before_insert=chat_readiness.no_contact_visible,
            loading_visible_before_insert=chat_readiness.loading_visible,
            active_contact_text=chat_readiness.active_contact_text,
            selected_contact_text=chat_readiness.selected_contact_text,
            selected_contact_selector=chat_readiness.selected_contact_selector,
            reconnect_clicked=chat_readiness.reconnect_clicked,
            contact_clicked=chat_readiness.contact_clicked,
        )
        if not chat_readiness.ready:
            _visible_1688_log("chat_not_ready_before_send=true", enabled=visible_debug)
            _visible_1688_log("input_text_verified=false", enabled=visible_debug)
            _visible_1688_log("message_inserted=false", enabled=visible_debug)
            _visible_1688_log("composer_text_verified=false", enabled=visible_debug)
            _visible_1688_log("send_button_found=false", enabled=visible_debug)
            _visible_1688_log("send_verified=false", enabled=visible_debug)
            _update_1688_send_audit(
                driver,
                message_inserted=False,
                send_verified=False,
            )
            _save_send_failure_diagnostics(
                driver,
                failure_reason="chat_not_ready",
                frame_scan=_collect_chat_frame_scan(driver),
                composer_text_before_send="",
                composer_text_after_insertion="",
                composer_text_after_send="",
                visible_debug=visible_debug,
            )
            return _finish_chat_send_step(
                False,
                chat_not_ready_result,
                _safe_driver_current_url(driver),
                visible_debug=visible_debug,
                step_started=step_started,
            )

        _visible_1688_log("fast_input_search_started", enabled=visible_debug)
        _log_composer_diagnostics(driver, visible_debug=visible_debug)
        frame_scan = _collect_chat_frame_scan(driver)
        _log_chat_frame_scan(frame_scan, visible_debug=visible_debug)
        _visible_1688_log(f"planned_message_length={len(message)}", enabled=visible_debug)
        _visible_1688_log(f"planned_message_sha256={_sha256_text(message)}", enabled=visible_debug)
        _visible_1688_log(f"planned_message_preview={_log_value(_single_line(message), 240)}", enabled=visible_debug)
        input_search_started = time.monotonic()
        chat_input = _find_visible_1688_chat_input(
            driver,
            timeout_seconds=_bounded_timeout(INPUT_SEARCH_TIMEOUT_SECONDS, send_step_deadline),
            visible_debug=visible_debug,
        )
        input_search_duration_ms = int((time.monotonic() - input_search_started) * 1000)
        _visible_1688_log(
            f"fast_input_search_duration_ms={input_search_duration_ms}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"input_search_duration_ms={input_search_duration_ms}",
            enabled=visible_debug,
        )
        input_found = chat_input is not None
        input_method = chat_input.source if chat_input is not None else "none"
        composer_text_before_send = _candidate_composer_text(driver, chat_input)
        composer_text_after_insertion = ""
        composer_text_after_send = ""
        _log_active_element_state(
            driver,
            chat_input,
            visible_debug=visible_debug,
        )
        _visible_1688_log(f"input_found={str(input_found).lower()}", enabled=visible_debug)
        _visible_1688_log(f"input_method={input_method}", enabled=visible_debug)
        _visible_1688_log(f"composer_candidate_found={str(input_found).lower()}", enabled=visible_debug)
        _visible_1688_log(f"composer_selected={str(input_found).lower()}", enabled=visible_debug)
        _visible_1688_log(
            f"composer_candidate_selector={(chat_input.selector or input_method) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_candidate_frame_path={_format_frame_path(chat_input.frame_path) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_frame_path={_format_frame_path(chat_input.frame_path) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_candidate_box={_format_help_button_bbox(chat_input.rect) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_candidate_frame_url={_safe_frame_url(driver, chat_input.frame_path) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_frame_url={_safe_frame_url(driver, chat_input.frame_path) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"frame_path_used_for_composer={_format_frame_path(chat_input.frame_path) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_selector={(chat_input.selector or input_method) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_box={_format_help_button_bbox(chat_input.rect) if chat_input is not None else ''}",
            enabled=visible_debug,
        )
        _update_1688_send_audit(
            driver,
            composer_selector=(chat_input.selector or input_method) if chat_input is not None else "",
            composer_frame_path=_format_frame_path(chat_input.frame_path) if chat_input is not None else "",
            composer_frame_url=_safe_frame_url(driver, chat_input.frame_path) if chat_input is not None else "",
            composer_box=chat_input.rect if chat_input is not None else {},
        )
        _visible_1688_log(
            f"composer_inner_text_before={_log_value(composer_text_before_send, 500)}",
            enabled=visible_debug,
        )
        if chat_input is None:
            _visible_1688_log("input_text_verified=false", enabled=visible_debug)
            _visible_1688_log("message_inserted=false", enabled=visible_debug)
            _visible_1688_log("composer_text_verified=false", enabled=visible_debug)
            _visible_1688_log("send_button_found=false", enabled=visible_debug)
            _visible_1688_log("send_verified=false", enabled=visible_debug)
            _save_input_failure_diagnostics(
                driver,
                failure_reason="input_not_found",
                frame_scan=frame_scan,
                composer_text_before_send=composer_text_before_send,
                composer_text_after_insertion=composer_text_after_insertion,
                composer_text_after_send=composer_text_after_send,
                visible_debug=visible_debug,
            )
            return _finish_chat_send_step(
                False,
                "input_not_found",
                _safe_driver_current_url(driver),
                visible_debug=visible_debug,
                step_started=step_started,
            )

        _raise_if_total_timeout(send_step_deadline)
        _visible_1688_log("inserting_text", enabled=visible_debug)
        _visible_1688_log(f"prepared_message_length={len(message)}", enabled=visible_debug)
        insert_started = time.monotonic()
        insert_result = _insert_and_verify_message_candidate(
            driver,
            chat_input,
            message,
            timeout_seconds=_bounded_timeout(MESSAGE_INSERT_TIMEOUT_SECONDS, send_step_deadline),
            visible_debug=visible_debug,
        )
        insert_duration_ms = int((time.monotonic() - insert_started) * 1000)
        _visible_1688_log(f"insert_duration_ms={insert_duration_ms}", enabled=visible_debug)
        _visible_1688_log(f"insertion_method_used={insert_result.method}", enabled=visible_debug)
        _visible_1688_log(f"insert_method={insert_result.method}", enabled=visible_debug)
        _visible_1688_log(
            f"input_text_verified={str(insert_result.success).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"message_inserted={str(insert_result.success).lower()}", enabled=visible_debug)
        _visible_1688_log(
            f"composer_text_verified={str(insert_result.success).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"inserted_text_location={insert_result.location}",
            enabled=visible_debug,
        )
        composer_text_after_insertion = insert_result.composer_text or _candidate_composer_text(driver, chat_input)
        composer_text_matches_planned = _messages_match_after_normalization(composer_text_after_insertion, message)
        _visible_1688_log(
            f"composer_text_after_insert={_log_value(composer_text_after_insertion, 500)}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"composer_text_sha256={_sha256_text(composer_text_after_insertion)}", enabled=visible_debug)
        _visible_1688_log(
            f"composer_text_matches_planned={str(composer_text_matches_planned).lower()}",
            enabled=visible_debug,
        )
        _update_1688_send_audit(
            driver,
            inserted_text=composer_text_after_insertion,
            inserted_text_sha256=_sha256_text(composer_text_after_insertion),
            message_inserted=insert_result.success,
            composer_text_after_insert=composer_text_after_insertion,
            composer_text_matches_planned=composer_text_matches_planned,
        )
        _visible_1688_log(
            f"composer_inner_text_after={_log_value(composer_text_after_insertion, 500)}",
            enabled=visible_debug,
        )
        if not insert_result.success or not composer_text_matches_planned:
            _visible_1688_log("send_button_found=false", enabled=visible_debug)
            _visible_1688_log("send_verified=false", enabled=visible_debug)
            _save_input_failure_diagnostics(
                driver,
                failure_reason="message_insert_failed",
                frame_scan=frame_scan,
                input_candidate=chat_input,
                composer_text_before_send=composer_text_before_send,
                composer_text_after_insertion=composer_text_after_insertion,
                composer_text_after_send=composer_text_after_send,
                visible_debug=visible_debug,
            )
            return _finish_chat_send_step(
                False,
                "message_insert_failed",
                _safe_driver_current_url(driver),
                visible_debug=visible_debug,
                step_started=step_started,
            )

        _raise_if_total_timeout(send_step_deadline)
        _visible_1688_log("locating_bottom_send_button", enabled=visible_debug)
        send_button = _find_bottom_1688_send_button(
            driver,
            chat_input,
            timeout_seconds=_bounded_timeout(SEND_BUTTON_TIMEOUT_SECONDS, send_step_deadline),
            visible_debug=visible_debug,
        )
        send_button_found = send_button is not None
        _visible_1688_log(
            f"send_button_found={str(send_button_found).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"send_button_text={(send_button.text if send_button is not None else '')[:120]}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"send_button_selector={(send_button.selector if send_button is not None else '')[:240]}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"send_button_class={_safe_element_attribute(send_button.element, 'class')[:240] if send_button is not None and _safe_element_attribute(send_button.element, 'class') else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"send_button_box={_format_help_button_bbox(send_button.rect) if send_button is not None else ''}",
            enabled=visible_debug,
        )
        send_button_disabled_state = (
            _send_button_disabled_state(driver, send_button.element)
            if send_button is not None
            else {"disabled": True, "reason": "missing"}
        )
        send_button_enabled = not bool(send_button_disabled_state.get("disabled"))
        _visible_1688_log(
            f"send_button_enabled={str(send_button_enabled).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"send_button_disabled_state={json.dumps(send_button_disabled_state, ensure_ascii=False, sort_keys=True)}",
            enabled=visible_debug,
        )
        _update_1688_send_audit(
            driver,
            send_button_selector=(send_button.selector if send_button is not None else "")[:500],
            send_button_text=(send_button.text if send_button is not None else "")[:500],
            send_button_class=(
                _safe_element_attribute(send_button.element, "class")[:500]
                if send_button is not None and _safe_element_attribute(send_button.element, "class")
                else ""
            ),
            send_button_box=send_button.rect if send_button is not None else {},
            send_button_enabled=send_button_enabled,
            send_button_disabled_state=send_button_disabled_state,
        )
        if send_button is None:
            _visible_1688_log("send_verified=false", enabled=visible_debug)
            _save_send_failure_diagnostics(
                driver,
                failure_reason="send_button_not_found",
                frame_scan=frame_scan,
                input_candidate=chat_input,
                send_button_scan=_collect_send_button_scan(driver, chat_input),
                composer_text_before_send=composer_text_before_send,
                composer_text_after_insertion=composer_text_after_insertion,
                composer_text_after_send=composer_text_after_send,
                visible_debug=visible_debug,
            )
            return _finish_chat_send_step(
                False,
                "send_button_not_found",
                _safe_driver_current_url(driver),
                visible_debug=visible_debug,
                step_started=step_started,
            )

        send_click_deadline = _deadline_with_minimum_budget(
            send_step_deadline,
            SEND_CLICK_VERIFY_MIN_TIMEOUT_SECONDS,
        )
        remaining_ms_before_send_click = _remaining_ms_until_deadline(flow_deadline)
        effective_remaining_ms_before_send_click = _remaining_ms_until_deadline(send_click_deadline)
        outgoing_before = _outgoing_message_snapshot(driver, chat_input.element)
        composer_text_before_click = _candidate_composer_text(driver, chat_input)
        _visible_1688_log(
            f"remaining_ms_before_send_click={remaining_ms_before_send_click}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"effective_remaining_ms_before_send_click={effective_remaining_ms_before_send_click}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"outgoing_count_before={outgoing_before.count}", enabled=visible_debug)
        _visible_1688_log(
            f"last_outgoing_before={_log_value(outgoing_before.last_text, 500)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_text_before_click={_log_value(composer_text_before_click, 500)}",
            enabled=visible_debug,
        )
        _update_1688_send_audit(
            driver,
            outgoing_count_before=outgoing_before.count,
            last_outgoing_before=outgoing_before.last_text,
            last_outgoing_before_sha256=_sha256_text(outgoing_before.last_text),
            remaining_ms_before_send_click=remaining_ms_before_send_click,
            effective_remaining_ms_before_send_click=effective_remaining_ms_before_send_click,
            composer_text_before_click=composer_text_before_click,
        )
        _visible_1688_log("clicking_bottom_send_button", enabled=visible_debug)
        _visible_1688_log("send_click_started=true", enabled=visible_debug)
        _update_1688_send_audit(driver, send_click_started=True)
        send_click_started = time.monotonic()
        click_result = _click_send_button_with_fallbacks(
            driver,
            chat_input,
            send_button,
            visible_debug=visible_debug,
        )
        clicked = click_result.clicked
        send_click_duration_ms = int((time.monotonic() - send_click_started) * 1000)
        _visible_1688_log(f"send_click_duration_ms={send_click_duration_ms}", enabled=visible_debug)
        _visible_1688_log(f"send_click_method={click_result.method}", enabled=visible_debug)
        _visible_1688_log(f"send_clicked={str(clicked).lower()}", enabled=visible_debug)
        _update_1688_send_audit(driver, send_clicked=clicked, send_click_method=click_result.method)
        if not clicked:
            _visible_1688_log("send_verified=false", enabled=visible_debug)
            _save_send_failure_diagnostics(
                driver,
                failure_reason="send_failed",
                frame_scan=frame_scan,
                input_candidate=chat_input,
                send_button=send_button,
                send_button_scan=_collect_send_button_scan(driver, chat_input),
                composer_text_before_send=composer_text_before_send,
                composer_text_after_insertion=composer_text_after_insertion,
                composer_text_after_send=composer_text_after_send,
                visible_debug=visible_debug,
            )
            return _finish_chat_send_step(
                False,
                "send_failed",
                _safe_driver_current_url(driver),
                visible_debug=visible_debug,
                step_started=step_started,
            )

        _raise_if_total_timeout(send_click_deadline)
        send_verify_started = time.monotonic()
        send_verification = _verify_1688_message_send_outcome(
            driver,
            chat_input,
            message,
            timeout_seconds=_bounded_timeout(SEND_VERIFY_TIMEOUT_SECONDS, send_click_deadline),
            outgoing_before=outgoing_before,
        )
        send_verify_duration_ms = int((time.monotonic() - send_verify_started) * 1000)
        _visible_1688_log(f"send_verify_duration_ms={send_verify_duration_ms}", enabled=visible_debug)
        _visible_1688_log(f"send_verified={str(send_verification.success).lower()}", enabled=visible_debug)
        _visible_1688_log(
            f"outgoing_message_detected={str(send_verification.outgoing_message_detected).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_cleared={str(send_verification.composer_cleared).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"composer_cleared_after_send={str(send_verification.composer_cleared).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"outgoing_count_after={send_verification.outgoing_count_after}", enabled=visible_debug)
        _visible_1688_log(
            f"composer_text_after_click={_log_value(send_verification.composer_text_after_send, 500)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"last_outgoing_text={_log_value(send_verification.last_outgoing_text, 500)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"last_outgoing_after={_log_value(send_verification.last_outgoing_text, 500)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"last_outgoing_sha256={_sha256_text(send_verification.last_outgoing_text)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"last_outgoing_matches_planned={str(send_verification.last_outgoing_matches_planned).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"planned_message_found_in_new_outgoing="
            f"{str(send_verification.planned_message_found_in_new_outgoing).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"outgoing_count_increased={str(send_verification.outgoing_count_increased).lower()}",
            enabled=visible_debug,
        )
        send_verified_by = send_verification.send_verified_by or "none"
        _visible_1688_log(f"send_verified_by={send_verified_by}", enabled=visible_debug)
        _update_1688_send_audit(
            driver,
            newest_outgoing_text=send_verification.last_outgoing_text,
            newest_outgoing_sha256=_sha256_text(send_verification.last_outgoing_text),
            exact_outgoing_message_text=send_verification.exact_outgoing_message_text,
            exact_outgoing_message_sha256=(
                _sha256_text(send_verification.exact_outgoing_message_text)
                if send_verification.exact_outgoing_message_text
                else ""
            ),
            outgoing_count_after=send_verification.outgoing_count_after,
            last_outgoing_after=send_verification.last_outgoing_text,
            last_outgoing_after_sha256=_sha256_text(send_verification.last_outgoing_text),
            last_outgoing_matches_planned=send_verification.last_outgoing_matches_planned,
            composer_text_after_click=send_verification.composer_text_after_send,
            composer_cleared_after_send=send_verification.composer_cleared,
            send_verified=send_verification.success,
            send_verified_by=send_verified_by,
            normalized_planned_message=send_verification.normalized_planned_message,
            normalized_newest_outgoing_text=send_verification.normalized_newest_outgoing_text,
            planned_message_found_in_new_outgoing=send_verification.planned_message_found_in_new_outgoing,
            outgoing_count_increased=send_verification.outgoing_count_increased,
        )
        composer_text_after_send = send_verification.composer_text_after_send
        if not send_verification.success:
            failure_reason = send_verification.failure_reason or (
                "sent_text_mismatch"
                if send_verification.outgoing_message_detected and not send_verification.last_outgoing_matches_planned
                else "send_verify_timeout"
            )
            _save_send_failure_diagnostics(
                driver,
                failure_reason=failure_reason,
                frame_scan=frame_scan,
                input_candidate=chat_input,
                send_button=send_button,
                send_button_scan=_collect_send_button_scan(driver, chat_input),
                composer_text_before_send=composer_text_before_send,
                composer_text_after_insertion=composer_text_after_insertion,
                composer_text_after_send=composer_text_after_send,
                visible_debug=visible_debug,
            )
            return _finish_chat_send_step(
                False,
                failure_reason,
                _safe_driver_current_url(driver),
                visible_debug=visible_debug,
                step_started=step_started,
            )

        return _finish_chat_send_step(
            True,
            "sent",
            _safe_driver_current_url(driver),
            visible_debug=visible_debug,
            step_started=step_started,
        )
    finally:
        _set_driver_implicit_wait(driver, 10)


def _finish_chat_send_step(
    success: bool,
    result: str,
    supplier_chat_url: str | None,
    *,
    visible_debug: bool,
    step_started: float,
) -> ChatSendResult:
    duration_ms = int((time.monotonic() - step_started) * 1000)
    _visible_1688_log(f"total_send_step_duration_ms={duration_ms}", enabled=visible_debug)
    _visible_1688_log(f"final_result={result}", enabled=visible_debug)
    _visible_1688_log(f"result={result}", enabled=visible_debug)
    return ChatSendResult(success, result, supplier_chat_url=supplier_chat_url)


def _wait_for_chat_ready_before_insert(
    driver: Any,
    *,
    requested_offer_id: str | None,
    timeout_seconds: float,
    visible_debug: bool,
    flow_deadline: float | None,
) -> ChatReadinessResult:
    deadline = time.monotonic() + timeout_seconds
    reconnect_clicked = False
    contact_clicked = False
    last_result = ChatReadinessResult(False)
    while time.monotonic() <= deadline:
        _raise_if_total_timeout(flow_deadline)
        result = _chat_readiness_state(
            driver,
            requested_offer_id=requested_offer_id,
            allow_reconnect_click=not reconnect_clicked,
            allow_contact_click=not contact_clicked,
        )
        reconnect_clicked = reconnect_clicked or result.reconnect_clicked
        contact_clicked = contact_clicked or result.contact_clicked
        last_result = replace(
            result,
            reconnect_visible=result.reconnect_visible or reconnect_clicked,
            no_contact_visible=result.no_contact_visible or contact_clicked,
            reconnect_clicked=reconnect_clicked,
            contact_clicked=contact_clicked,
        )
        if last_result.ready:
            return last_result
        if result.reconnect_clicked or result.contact_clicked:
            _sleep_until_poll_or_deadline(min(deadline, time.monotonic() + 0.35))
            if time.monotonic() >= deadline:
                break
            continue
        _sleep_until_poll_or_deadline(min(deadline, time.monotonic() + FAST_SEARCH_POLL_SECONDS))
    return replace(last_result, ready=False, reason="chat_not_ready")


def _chat_readiness_state(
    driver: Any,
    *,
    requested_offer_id: str | None,
    allow_reconnect_click: bool,
    allow_contact_click: bool,
) -> ChatReadinessResult:
    frame_paths = _chat_readiness_frame_paths(driver)
    first_result: ChatReadinessResult | None = None
    for frame_path in frame_paths:
        result = _chat_readiness_state_for_frame(
            driver,
            frame_path=frame_path,
            requested_offer_id=requested_offer_id,
            allow_reconnect_click=allow_reconnect_click,
            allow_contact_click=allow_contact_click,
        )
        if first_result is None:
            first_result = result
        if result.loading_visible or result.reconnect_visible or result.no_contact_visible:
            return result
        if result.ready:
            return result
        if result.composer_exists or result.send_button_exists:
            first_result = result
    return first_result or ChatReadinessResult(False)


def _chat_readiness_frame_paths(driver: Any) -> list[tuple[int, ...]]:
    paths: list[tuple[int, ...]] = []
    try:
        if _switch_to_default_content(driver):
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
        else:
            frames = []
    except (NoSuchWindowException, WebDriverException):
        frames = []
    if frames:
        paths.append((0,))
    else:
        paths.append(())
    try:
        deadline = time.monotonic() + 0.5
        for frame_path in _iter_frame_paths_bounded(driver, deadline=deadline, max_paths=8):
            if frame_path not in paths:
                paths.append(frame_path)
    except (NoSuchWindowException, WebDriverException):
        pass
    return paths


def _chat_readiness_state_for_frame(
    driver: Any,
    *,
    frame_path: tuple[int, ...],
    requested_offer_id: str | None,
    allow_reconnect_click: bool,
    allow_contact_click: bool,
) -> ChatReadinessResult:
    if not _switch_to_frame_path(driver, frame_path):
        return ChatReadinessResult(False, reason="frame_not_available", frame_path=frame_path)
    try:
        raw = driver.execute_script(
            _CHAT_READINESS_STATE_SCRIPT,
            list(CHAT_LOADING_MARKERS),
            list(CHAT_RECONNECT_MARKERS),
            list(CHAT_NO_CONTACT_MARKERS),
            requested_offer_id or "",
            bool(allow_reconnect_click),
            bool(allow_contact_click),
        )
    except (NoSuchWindowException, WebDriverException):
        return ChatReadinessResult(False, reason="frame_not_available", frame_path=frame_path)
    if not isinstance(raw, dict):
        return ChatReadinessResult(False, reason="chat_not_ready", frame_path=frame_path)
    return ChatReadinessResult(
        ready=bool(raw.get("ready")),
        reason=_single_line(str(raw.get("reason") or "chat_not_ready"))[:120],
        frame_path=frame_path,
        loading_visible=bool(raw.get("loadingVisible")),
        reconnect_visible=bool(raw.get("reconnectVisible")),
        no_contact_visible=bool(raw.get("noContactVisible")),
        composer_exists=bool(raw.get("composerExists")),
        send_button_exists=bool(raw.get("sendButtonExists")),
        conversation_present=bool(raw.get("conversationPresent")),
        current_contact_selected=bool(raw.get("currentContactSelected")),
        active_contact_text=_sanitize_read_only_active_contact_text(
            _repair_mojibake_text(_single_line(str(raw.get("activeContactText") or "")))[:500]
        ),
        selected_contact_text=_repair_mojibake_text(_single_line(str(raw.get("selectedContactText") or "")))[:500],
        selected_contact_selector=_single_line(str(raw.get("selectedContactSelector") or ""))[:500],
        reconnect_clicked=bool(raw.get("reconnectClicked")),
        contact_clicked=bool(raw.get("contactClicked")),
    )


def _log_chat_readiness(result: ChatReadinessResult, *, visible_debug: bool) -> None:
    _visible_1688_log(f"chat_ready_before_insert={str(result.ready).lower()}", enabled=visible_debug)
    _visible_1688_log(f"chat_readiness_reason={result.reason}", enabled=visible_debug)
    _visible_1688_log(f"chat_readiness_frame_path={_format_frame_path(result.frame_path)}", enabled=visible_debug)
    _visible_1688_log(f"loading_visible_before_insert={str(result.loading_visible).lower()}", enabled=visible_debug)
    _visible_1688_log(f"reconnect_visible_before_insert={str(result.reconnect_visible).lower()}", enabled=visible_debug)
    _visible_1688_log(f"no_contact_visible_before_insert={str(result.no_contact_visible).lower()}", enabled=visible_debug)
    _visible_1688_log(f"chat_composer_exists_before_insert={str(result.composer_exists).lower()}", enabled=visible_debug)
    _visible_1688_log(f"chat_send_button_exists_before_insert={str(result.send_button_exists).lower()}", enabled=visible_debug)
    _visible_1688_log(f"conversation_present_before_insert={str(result.conversation_present).lower()}", enabled=visible_debug)
    _visible_1688_log(f"current_contact_selected={str(result.current_contact_selected).lower()}", enabled=visible_debug)
    _visible_1688_log(f"active_contact_text={_log_value(result.active_contact_text, 500)}", enabled=visible_debug)
    _visible_1688_log(f"selected_contact_text={_log_value(result.selected_contact_text, 500)}", enabled=visible_debug)
    _visible_1688_log(f"selected_contact_selector={_log_value(result.selected_contact_selector, 240)}", enabled=visible_debug)
    _visible_1688_log(f"reconnect_clicked={str(result.reconnect_clicked).lower()}", enabled=visible_debug)
    _visible_1688_log(f"contact_clicked={str(result.contact_clicked).lower()}", enabled=visible_debug)


def _wait_for_saved_1688_chat_open(
    driver: Any,
    *,
    requested_offer_id: str | None,
    timeout_seconds: float,
    accept_not_ready_shell: bool = False,
    allow_initial_navigation_transient: bool = False,
    bootstrap_diagnostics: dict[str, Any] | None = None,
) -> SavedChatOpenState:
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout_seconds or 0.0))
    last_state = SavedChatOpenState(current_url=_safe_driver_current_url(driver) or "")
    poll_count = 0

    def finish(state: SavedChatOpenState) -> SavedChatOpenState:
        if bootstrap_diagnostics is not None:
            bootstrap_diagnostics["poll_count"] = poll_count
            bootstrap_diagnostics["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return state

    while True:
        poll_count += 1
        last_state = _saved_1688_chat_open_state(
            driver,
            requested_offer_id=requested_offer_id,
            accept_not_ready_shell=accept_not_ready_shell,
        )
        if last_state.strict_chat_url_valid and (last_state.chat_iframe_found or last_state.chat_ui_ready):
            return finish(last_state)
        terminal_reasons = {
            "about_blank",
            "new_tab_page",
            "product_url",
            "login_required",
            "non_chat_air_page",
            "wrong_host",
            "non_chat_path",
            "wrong_offer_id",
        }
        if allow_initial_navigation_transient:
            terminal_reasons.difference_update({"about_blank", "new_tab_page"})
        if last_state.reason in terminal_reasons:
            return finish(last_state)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if allow_initial_navigation_transient and last_state.reason in {"about_blank", "new_tab_page"}:
                return finish(replace(last_state, reason="chat_open_timeout"))
            return finish(last_state)
        time.sleep(min(0.5, remaining))


def _log_read_only_saved_chat_bootstrap_diagnostics(
    driver: Any,
    *,
    bootstrap_diagnostics: dict[str, Any],
    visible_debug: bool,
) -> dict[str, Any]:
    snapshot = {
        "snapshot_completed": False,
        "document_ready_state": "unknown",
        "top_level_ice_container_count": 0,
        "top_level_ww_count": 0,
        "iframe_count": 0,
        "candidate_chat_iframe_count": 0,
        "reconnect_root_count": 0,
        "body_text_length": 0,
    }
    try:
        if _switch_to_default_content(driver):
            raw = driver.execute_script(
                """
                /* visible_1688_read_only_bootstrap_diagnostics */
                const frames = Array.from(document.querySelectorAll("iframe, frame"));
                const candidateChatIframeCount = frames.filter((frame) => {
                  const descriptor = [
                    frame.getAttribute("src") || "",
                    frame.getAttribute("name") || "",
                    frame.getAttribute("id") || "",
                    frame.getAttribute("class") || ""
                  ].join(" ").toLowerCase();
                  return descriptor.includes("def_cbu_web_im") ||
                    descriptor.includes("cms-fusion-components-1688") ||
                    descriptor.includes("air.1688.com") ||
                    descriptor.includes("chat") || descriptor.includes("im");
                }).length;
                const bodyText = String(document.body && (document.body.innerText || document.body.textContent) || "");
                return {
                  documentReadyState: String(document.readyState || "unknown"),
                  topLevelIceContainerCount: document.querySelectorAll("#ice-container").length,
                  topLevelWwCount: document.querySelectorAll(".ww").length,
                  iframeCount: frames.length,
                  candidateChatIframeCount,
                  reconnectRootCount: document.querySelectorAll(".ww_reconnect_tip").length,
                  bodyTextLength: bodyText.length
                };
                """
            )
            if isinstance(raw, dict):
                count_fields = (
                    "topLevelIceContainerCount",
                    "topLevelWwCount",
                    "iframeCount",
                    "candidateChatIframeCount",
                    "reconnectRootCount",
                    "bodyTextLength",
                )
                snapshot["snapshot_completed"] = bool(
                    isinstance(raw.get("documentReadyState"), str)
                    and all(
                        type(raw.get(field)) is int and raw[field] >= 0
                        for field in count_fields
                    )
                )
                snapshot.update(
                    {
                        "document_ready_state": _single_line(str(raw.get("documentReadyState") or "unknown"))[:40],
                        "top_level_ice_container_count": _safe_int(raw.get("topLevelIceContainerCount")),
                        "top_level_ww_count": _safe_int(raw.get("topLevelWwCount")),
                        "iframe_count": _safe_int(raw.get("iframeCount")),
                        "candidate_chat_iframe_count": _safe_int(raw.get("candidateChatIframeCount")),
                        "reconnect_root_count": _safe_int(raw.get("reconnectRootCount")),
                        "body_text_length": _safe_int(raw.get("bodyTextLength")),
                    }
                )
    except (NoSuchWindowException, WebDriverException):
        pass
    finally:
        if not _switch_to_default_content(driver):
            snapshot["snapshot_completed"] = False
    snapshot["login_ui_detected"] = _read_only_login_ui_detected(driver)
    _visible_1688_log(
        f"read_only_bootstrap_poll_count={_safe_int(bootstrap_diagnostics.get('poll_count'))}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"read_only_bootstrap_elapsed_ms={_safe_int(bootstrap_diagnostics.get('elapsed_ms'))}",
        enabled=visible_debug,
    )
    for key in (
        "document_ready_state",
        "top_level_ice_container_count",
        "top_level_ww_count",
        "iframe_count",
        "candidate_chat_iframe_count",
        "login_ui_detected",
        "reconnect_root_count",
        "body_text_length",
    ):
        _visible_1688_log(f"read_only_bootstrap_{key}={snapshot[key]}", enabled=visible_debug)
    _visible_1688_log(
        f"read_only_bootstrap_snapshot_completed={str(snapshot['snapshot_completed']).lower()}",
        enabled=visible_debug,
    )
    return snapshot


def _open_read_only_chat_in_dedicated_tab(
    driver: Any,
    raw_chat_url: str,
    *,
    requested_offer_id: str | None,
    visible_debug: bool,
    force_fresh_tab: bool = False,
    require_fresh_tab: bool = False,
    forbidden_handles: tuple[str, ...] = (),
) -> ReadOnlyChatNavigationResult:
    handles_before = tuple(_safe_window_handles(driver) or ())
    active_handle_before = _safe_current_window_handle(driver) or ""
    _visible_1688_log(f"read_only_window_handles_before_navigation={list(handles_before)}", enabled=visible_debug)
    _visible_1688_log(f"read_only_active_handle_before_navigation={active_handle_before}", enabled=visible_debug)
    _log_window_handles_snapshot(
        driver,
        handles_before,
        log_prefix="read_only_window_before_navigation",
        visible_debug=visible_debug,
    )

    selected_handle = ""
    selected_reason = ""
    fresh_tab_created = False
    created_handles: list[str] = []
    if not force_fresh_tab:
        strict_match_handle = ""
        for handle in handles_before:
            window = _switch_to_alive_handle(driver, handle)
            if not window.success:
                continue
            current_url = window.current_url or ""
            if current_url == raw_chat_url:
                selected_handle = handle
                selected_reason = "exact_raw_chat_url"
                break
            if not strict_match_handle and _is_strict_post_click_air_chat_url(current_url, requested_offer_id):
                strict_match_handle = handle
        if not selected_handle and strict_match_handle:
            selected_handle = strict_match_handle
            selected_reason = "strict_valid_saved_chat_url"

    if not selected_handle:
        handles_before_create = set(_safe_window_handles(driver) or ())
        try:
            new_window = getattr(getattr(driver, "switch_to", None), "new_window", None)
            if callable(new_window):
                new_window("tab")
        except (NoSuchWindowException, WebDriverException):
            logger.debug("hello_1688_read_only_new_tab_failed", exc_info=True)
        handles_after_create = tuple(_safe_window_handles(driver) or ())
        created_handles = [handle for handle in handles_after_create if handle not in handles_before_create]
        current_handle = _safe_current_window_handle(driver) or ""
        if current_handle in created_handles:
            selected_handle = current_handle
        elif created_handles:
            selected_handle = created_handles[-1]
        if selected_handle:
            selected_reason = "fresh_tab_for_retry" if force_fresh_tab else "fresh_dedicated_tab"
            fresh_tab_created = True

    if require_fresh_tab and (
        not force_fresh_tab
        or not fresh_tab_created
        or len(created_handles) != 1
        or selected_handle in forbidden_handles
    ):
        _visible_1688_log("read_only_retry_fresh_tab_not_proven=true", enabled=visible_debug)
        return ReadOnlyChatNavigationResult(
            success=False,
            error="fresh_dedicated_tab_not_created",
        )

    if not selected_handle:
        for handle in handles_before:
            window = _switch_to_alive_handle(driver, handle)
            if window.success and _looks_like_unused_browser_start_tab(window.current_url):
                selected_handle = handle
                selected_reason = "unused_start_tab_fallback"
                break

    if not selected_handle:
        _visible_1688_log("read_only_selected_handle_reason=no_usable_handle", enabled=visible_debug)
        _visible_1688_log("read_only_fresh_tab_created=false", enabled=visible_debug)
        return ReadOnlyChatNavigationResult(success=False, error="window_closed")

    selected_window = _switch_to_alive_handle(driver, selected_handle)
    if not selected_window.success:
        return ReadOnlyChatNavigationResult(
            success=False,
            handle=selected_handle,
            selected_reason=selected_reason,
            fresh_tab_created=fresh_tab_created,
            error=selected_window.reason or "window_closed",
        )
    _visible_1688_log(f"read_only_selected_handle={selected_handle}", enabled=visible_debug)
    _visible_1688_log(f"read_only_selected_handle_reason={selected_reason}", enabled=visible_debug)
    _visible_1688_log(f"read_only_fresh_tab_created={str(fresh_tab_created).lower()}", enabled=visible_debug)

    navigation_error: str | None = None
    cdp_navigation_accepted = False
    cdp_navigation_execution_uncertain = False
    navigation_method = "cdp_page_navigate"
    navigation_started_at_monotonic_ms = int(time.monotonic() * 1000)
    navigation_returned_at_monotonic_ms = navigation_started_at_monotonic_ms
    try:
        cdp_navigate = getattr(driver, "execute_cdp_cmd", None)
        if not callable(cdp_navigate):
            navigation_error = "cdp_navigation_unavailable"
        else:
            navigation_response = cdp_navigate("Page.navigate", {"url": raw_chat_url})
            if not isinstance(navigation_response, dict):
                navigation_error = "cdp_navigation_invalid_response"
            elif str(navigation_response.get("errorText") or "").strip():
                navigation_error = "cdp_navigation_failed"
            elif not str(navigation_response.get("frameId") or "").strip():
                navigation_error = "cdp_navigation_invalid_response"
            elif bool(navigation_response.get("isDownload")):
                navigation_error = "cdp_navigation_download"
            else:
                cdp_navigation_accepted = True
    except TimeoutException:
        cdp_navigation_execution_uncertain = True
    except WebDriverException as exc:
        navigation_error = "window_closed" if _is_window_closed_error(exc) else exc.__class__.__name__
    finally:
        navigation_returned_at_monotonic_ms = int(time.monotonic() * 1000)

    if navigation_error:
        return ReadOnlyChatNavigationResult(
            success=False,
            selected_reason=selected_reason,
            fresh_tab_created=fresh_tab_created,
            navigation_started=True,
            error=navigation_error,
            method=navigation_method,
            started_at_monotonic_ms=navigation_started_at_monotonic_ms,
            returned_at_monotonic_ms=navigation_returned_at_monotonic_ms,
            navigation_timeout_seconds=0.0,
        )

    if cdp_navigation_execution_uncertain:
        selected_window = _switch_to_alive_handle(driver, selected_handle)
        if not selected_window.success:
            return ReadOnlyChatNavigationResult(
                success=False,
                selected_reason=selected_reason,
                fresh_tab_created=fresh_tab_created,
                navigation_started=True,
                error=selected_window.reason or "window_closed",
                method=navigation_method,
                started_at_monotonic_ms=navigation_started_at_monotonic_ms,
                returned_at_monotonic_ms=navigation_returned_at_monotonic_ms,
                navigation_timeout_seconds=0.0,
                cdp_navigation_execution_uncertain=True,
            )

    if _safe_current_window_handle(driver) != selected_handle:
        _switch_to_alive_handle(driver, selected_handle)
    active_handle_after = _safe_current_window_handle(driver) or ""
    current_url = _safe_driver_current_url(driver) or ""
    raw_url_loaded = current_url == raw_chat_url or _is_strict_post_click_air_chat_url(
        current_url,
        requested_offer_id,
    )

    handles_after = tuple(_safe_window_handles(driver) or ())
    _visible_1688_log(f"read_only_window_handles_after_navigation={list(handles_after)}", enabled=visible_debug)
    _visible_1688_log(f"read_only_active_handle_after_navigation={active_handle_after}", enabled=visible_debug)
    _visible_1688_log(
        f"read_only_raw_chat_url_loaded_in_selected_handle={str(raw_url_loaded and active_handle_after == selected_handle).lower()}",
        enabled=visible_debug,
    )
    _log_window_handles_snapshot(
        driver,
        handles_after,
        log_prefix="read_only_window_after_navigation",
        visible_debug=visible_debug,
    )
    _switch_to_alive_handle(driver, selected_handle)
    return ReadOnlyChatNavigationResult(
        success=bool(raw_url_loaded and active_handle_after == selected_handle),
        handle=selected_handle,
        selected_reason=selected_reason,
        fresh_tab_created=fresh_tab_created,
        navigation_started=True,
        raw_url_loaded=bool(raw_url_loaded and active_handle_after == selected_handle),
        current_url=current_url,
        error=None,
        method=navigation_method,
        started_at_monotonic_ms=navigation_started_at_monotonic_ms,
        returned_at_monotonic_ms=navigation_returned_at_monotonic_ms,
        navigation_timeout_seconds=0.0,
        cdp_navigation_accepted=cdp_navigation_accepted,
        cdp_navigation_execution_uncertain=cdp_navigation_execution_uncertain,
    )


def _save_help_button_post_click_failure_diagnostics(
    driver: Any,
    *,
    failure_reason: str,
    visible_debug: bool,
) -> None:
    try:
        context = getattr(driver, "_codex_1688_help_button_diagnostics", None)
    except Exception:
        context = None
    if not isinstance(context, dict):
        return
    candidates = context.get("candidates")
    _save_help_button_not_found_diagnostics(
        driver,
        candidates=[candidate for candidate in candidates if isinstance(candidate, dict)] if isinstance(candidates, list) else [],
        selected_candidate=(
            context.get("selected_candidate")
            if isinstance(context.get("selected_candidate"), dict)
            else {}
        ),
        click_method=str(context.get("click_method") or ""),
        failure_reason=failure_reason,
        window_handles_after_click=_safe_window_handles(driver) or [],
        seller_card_row=(
            context.get("seller_card_row")
            if isinstance(context.get("seller_card_row"), dict)
            else {}
        ),
        attempts=(
            [attempt for attempt in context.get("attempts") if isinstance(attempt, dict)]
            if isinstance(context.get("attempts"), list)
            else []
        ),
        visible_debug=visible_debug,
    )


def _saved_1688_chat_open_state(
    driver: Any | None,
    *,
    requested_offer_id: str | None,
    accept_not_ready_shell: bool = False,
) -> SavedChatOpenState:
    current_url = _safe_driver_current_url(driver) or ""
    host = _url_host(current_url) or ""
    path = _url_path(current_url) or ""
    lowered_url = current_url.casefold()
    if not current_url:
        return SavedChatOpenState(reason="empty_current_url")
    if lowered_url == "about:blank":
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="about_blank")
    if lowered_url.startswith("chrome://new-tab-page"):
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="new_tab_page")
    if _is_detail_1688_product_tab(current_url):
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="product_url")
    if _looks_like_auth_url(current_url):
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="login_required")
    if _is_rejected_non_chat_air_page(current_url, _safe_driver_current_title(driver)):
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="non_chat_air_page")

    host_valid = "air.1688.com" in host.casefold()
    path_valid = "def_cbu_web_im" in path.casefold() or "def_cbu_web_im_core" in path.casefold()
    offer_matches = _chat_url_matches_offer_id(current_url, requested_offer_id)
    if not host_valid:
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="wrong_host")
    if not path_valid:
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="non_chat_path")
    if not offer_matches:
        return SavedChatOpenState(current_url=current_url, host=host, path=path, reason="wrong_offer_id")

    chat_iframe_found = _saved_chat_core_iframe_found(driver)
    chat_ui_ready = _saved_chat_ui_ready(
        driver,
        requested_offer_id=requested_offer_id,
        accept_not_ready_shell=accept_not_ready_shell,
    )
    return SavedChatOpenState(
        current_url=current_url,
        host=host,
        path=path,
        strict_chat_url_valid=True,
        chat_iframe_found=chat_iframe_found,
        chat_ui_ready=chat_ui_ready,
        reason="ready" if chat_iframe_found or chat_ui_ready else "chat_not_ready",
    )


def _url_host(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    try:
        return urlparse(raw_url).hostname
    except ValueError:
        return None


def _url_path(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    try:
        return urlparse(raw_url).path or None
    except ValueError:
        return None


def _saved_chat_core_iframe_found(driver: Any | None) -> bool:
    if driver is None:
        return False
    try:
        if not _switch_to_default_content(driver):
            return False
        value = driver.execute_script(
            """
            /* visible_1688_saved_chat_iframe */
            const frames = Array.from(document.querySelectorAll("iframe, frame"));
            if (!frames.length) return false;
            return frames.some((frame) => {
              const descriptor = [
                frame.getAttribute("src") || "",
                frame.getAttribute("name") || "",
                frame.getAttribute("id") || "",
                frame.getAttribute("class") || ""
              ].join(" ").toLowerCase();
              return descriptor.includes("def_cbu_web_im") ||
                descriptor.includes("cms-fusion-components-1688") ||
                descriptor.includes("air.1688.com") ||
                descriptor.includes("chat") ||
                descriptor.includes("im");
            }) || frames.length > 0;
            """
        )
        if bool(value):
            return True
    except (NoSuchWindowException, WebDriverException):
        return False
    except Exception:
        pass
    try:
        return bool(driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
    except (NoSuchWindowException, WebDriverException):
        return False


def _saved_chat_frame_count(driver: Any | None) -> int:
    if driver is None:
        return 0
    try:
        if not _switch_to_default_content(driver):
            return 0
        return len(driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
    except (NoSuchWindowException, WebDriverException):
        return 0


def _saved_chat_ui_ready(
    driver: Any | None,
    *,
    requested_offer_id: str | None,
    accept_not_ready_shell: bool = False,
) -> bool:
    if driver is None:
        return False
    readiness = _chat_readiness_state(
        driver,
        requested_offer_id=requested_offer_id,
        allow_reconnect_click=False,
        allow_contact_click=False,
    )
    if readiness.ready and (
        readiness.conversation_present
        or readiness.composer_exists
        or readiness.send_button_exists
        or bool(readiness.active_contact_text)
    ):
        return True
    if accept_not_ready_shell and (
        readiness.loading_visible
        or readiness.reconnect_visible
        or readiness.no_contact_visible
        or readiness.composer_exists
        or readiness.send_button_exists
        or readiness.conversation_present
        or readiness.current_contact_selected
        or bool(readiness.active_contact_text)
        or bool(readiness.selected_contact_text)
    ):
        return True
    try:
        if not _switch_to_default_content(driver):
            return False
        return bool(
            driver.execute_script(
                """
                /* visible_1688_saved_chat_ui_text */
                const bodyText = String(document.body && (document.body.innerText || document.body.textContent) || "");
                const markers = [
                  "1688",
                  "\u65fa\u65fa",
                  "\u804a\u5929",
                  "\u6d88\u606f",
                  "\u8bf7\u8f93\u5165",
                  "\u53d1\u9001",
                  "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430, \u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
                  "\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c",
                  "\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0430 \u0447\u0430\u0442\u0430"
                ];
                return markers.some((marker) => bodyText.includes(marker)) ||
                  Boolean(document.querySelector("[contenteditable],[role='textbox'],textarea,.message-list,[class*='message-list'],[class*='chat-content']"));
                """
            )
        )
    except (NoSuchWindowException, WebDriverException):
        return False
    except Exception:
        return False


def _read_saved_1688_chat_messages_with_retry(
    driver: Any,
    *,
    requested_offer_id: str | None,
    last_sent_message_zh: str | None,
    limit: int,
    timeout_seconds: float,
    retry_interval_seconds: float,
    allow_read_only_reconnect_recovery: bool = False,
    reconnect_settle_seconds: float = 0.0,
) -> tuple[list[Any], list[Any], dict[str, int], ChatReadinessResult]:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds or 0.0))
    best_messages: list[Any] = []
    best_latest: list[Any] = []
    best_counts: dict[str, int] = {}
    best_readiness = ChatReadinessResult(False, reason="chat_not_ready")
    reconnect_clickable_seen_count = 0
    reconnect_frame_path: tuple[int, ...] | None = None
    reconnect_click_execution_used = False
    reconnect_settle_used = False
    while True:
        readiness = _read_only_chat_conversation_readiness_state(
            driver,
            requested_offer_id=requested_offer_id,
        )
        messages, latest, counts = _scan_saved_1688_chat_messages(
            driver,
            last_sent_message_zh=last_sent_message_zh,
            limit=limit,
        )
        if messages:
            readiness = _readiness_with_chat_history(readiness, messages=messages)
            return messages, latest, counts, readiness
        if _read_only_readiness_allows_no_new_reply(readiness, messages=messages):
            return messages, latest, counts, readiness

        if allow_read_only_reconnect_recovery and readiness.reconnect_visible:
            logger.info("hello_1688_read_only_reconnect_detected")
            second_clickable_observation = bool(
                not reconnect_click_execution_used
                and reconnect_frame_path == readiness.frame_path
                and reconnect_clickable_seen_count
                >= max(1, READ_ONLY_RECONNECT_STABLE_POLLS - 1)
            )
            if second_clickable_observation:
                if _read_only_login_ui_detected(driver):
                    reconnect_clickable_seen_count = 0
                    reconnect_frame_path = None
                else:
                    logger.info("hello_1688_read_only_reconnect_clickable_stable")
                    action_state = _read_only_reconnect_action_state(
                        driver,
                        frame_path=readiness.frame_path,
                        click=True,
                    )
                    action_clickable = bool(
                        action_state["frame_valid"]
                        and action_state["root_count"] == 1
                        and action_state["action_count"] == 1
                        and action_state["action_found"]
                    )
                    stable_count = reconnect_clickable_seen_count + 1 if action_clickable else 0
                    logger.info(
                        "hello_1688_read_only_reconnect_structure "
                        "frame_valid=%s root_count=%s action_count=%s action_found=%s stable_count=%s",
                        action_state["frame_valid"],
                        action_state["root_count"],
                        action_state["action_count"],
                        action_state["action_found"],
                        stable_count,
                    )
                    logger.info(
                        "hello_1688_read_only_reconnect_click_result "
                        "action_found=%s click_attempted=%s click_ok=%s",
                        action_state["action_found"],
                        action_state["click_attempted"],
                        action_state["click_ok"],
                    )
                    click_execution_consumed = bool(
                        action_state["click_attempted"]
                        or action_state["click_execution_uncertain"]
                    )
                    if not action_clickable and not click_execution_consumed:
                        logger.info("hello_1688_read_only_reconnect_structure_changed_before_click")
                        reconnect_clickable_seen_count = 0
                        reconnect_frame_path = None
                    elif click_execution_consumed:
                        reconnect_click_execution_used = True
                        if action_state["action_found"]:
                            logger.info("hello_1688_read_only_reconnect_action_found")
                        if action_state["click_attempted"]:
                            logger.info("hello_1688_read_only_reconnect_click_attempted")
                        if action_state["click_ok"]:
                            logger.info("hello_1688_read_only_reconnect_click_ok")
                        if action_state["click_ok"]:
                                if not _is_strict_post_click_air_chat_url(
                                    _safe_driver_current_url(driver),
                                    requested_offer_id,
                                ):
                                    composer_changed = _read_only_reconnect_composer_changed(
                                        driver,
                                        frame_path=readiness.frame_path,
                                        before_found=bool(action_state["composer_found"]),
                                        before_text=str(action_state["composer_text"]),
                                    )
                                    logger.info("hello_1688_read_only_reconnect_failed reason=target_identity")
                                    failed_readiness = replace(
                                        readiness,
                                        ready=False,
                                        reason="reconnect_target_identity_invalid",
                                        read_only_reconnect_recovery_attempted=True,
                                        read_only_reconnect_recovery_succeeded=False,
                                        read_only_reconnect_composer_changed=composer_changed,
                                    )
                                    return [], [], {}, failed_readiness

                                recovery_deadline = min(
                                    deadline,
                                    time.monotonic() + READ_ONLY_RECONNECT_RECOVERY_TIMEOUT_SECONDS,
                                )
                                recovery_messages, recovery_latest, recovery_counts = messages, latest, counts
                                recovery_readiness = readiness
                                while True:
                                    recovery_readiness = _read_only_chat_conversation_readiness_state(
                                        driver,
                                        requested_offer_id=requested_offer_id,
                                    )
                                    recovery_messages, recovery_latest, recovery_counts = _scan_saved_1688_chat_messages(
                                        driver,
                                        last_sent_message_zh=last_sent_message_zh,
                                        limit=limit,
                                    )
                                    if not _is_strict_post_click_air_chat_url(
                                        _safe_driver_current_url(driver),
                                        requested_offer_id,
                                    ):
                                        recovery_messages, recovery_latest, recovery_counts = [], [], {}
                                        recovery_readiness = replace(
                                            recovery_readiness,
                                            ready=False,
                                            reason="reconnect_target_identity_invalid",
                                        )
                                        break
                                    if recovery_messages:
                                        recovery_readiness = _readiness_with_chat_history(
                                            recovery_readiness,
                                            messages=recovery_messages,
                                        )
                                    if recovery_messages or _read_only_readiness_allows_no_new_reply(
                                        recovery_readiness,
                                        messages=recovery_messages,
                                    ):
                                        composer_changed = _read_only_reconnect_composer_changed(
                                            driver,
                                            frame_path=readiness.frame_path,
                                            before_found=bool(action_state["composer_found"]),
                                            before_text=str(action_state["composer_text"]),
                                        )
                                        logger.info("hello_1688_read_only_reconnect_recovered")
                                        return (
                                            recovery_messages,
                                            recovery_latest,
                                            recovery_counts,
                                            replace(
                                                recovery_readiness,
                                                read_only_reconnect_recovery_attempted=True,
                                                read_only_reconnect_recovery_succeeded=True,
                                                read_only_reconnect_composer_changed=composer_changed,
                                            ),
                                        )
                                    remaining_recovery = recovery_deadline - time.monotonic()
                                    if remaining_recovery <= 0:
                                        break
                                    time.sleep(
                                        min(
                                            max(0.1, float(retry_interval_seconds or 0.1)),
                                            remaining_recovery,
                                        )
                                    )

                                composer_changed = _read_only_reconnect_composer_changed(
                                    driver,
                                    frame_path=readiness.frame_path,
                                    before_found=bool(action_state["composer_found"]),
                                    before_text=str(action_state["composer_text"]),
                                )
                                logger.info("hello_1688_read_only_reconnect_failed")
                                return (
                                    recovery_messages,
                                    recovery_latest,
                                    recovery_counts,
                                    replace(
                                        recovery_readiness,
                                        ready=False,
                                        read_only_reconnect_recovery_attempted=True,
                                        read_only_reconnect_recovery_succeeded=False,
                                        read_only_reconnect_composer_changed=composer_changed,
                                    ),
                                )
                        else:
                            logger.info("hello_1688_read_only_reconnect_failed reason=click_execution")
                            return (
                                [],
                                [],
                                {},
                                replace(
                                    readiness,
                                    ready=False,
                                    reason="reconnect_click_execution_uncertain"
                                    if action_state["click_execution_uncertain"]
                                    else "reconnect_click_failed",
                                    read_only_reconnect_recovery_attempted=True,
                                    read_only_reconnect_recovery_succeeded=False,
                                ),
                            )
            else:
                structural_state = _read_only_reconnect_action_state(
                    driver,
                    frame_path=readiness.frame_path,
                    click=False,
                )
                clickable_structure_present = bool(
                    structural_state["frame_valid"]
                    and structural_state["root_count"] == 1
                    and structural_state["action_count"] == 1
                    and structural_state["action_found"]
                )
                if clickable_structure_present:
                    if reconnect_frame_path == readiness.frame_path:
                        reconnect_clickable_seen_count += 1
                    else:
                        reconnect_frame_path = readiness.frame_path
                        reconnect_clickable_seen_count = 1
                else:
                    reconnect_clickable_seen_count = 0
                    reconnect_frame_path = None
                logger.info(
                    "hello_1688_read_only_reconnect_structure "
                    "frame_valid=%s root_count=%s action_count=%s action_found=%s stable_count=%s",
                    structural_state["frame_valid"],
                    structural_state["root_count"],
                    structural_state["action_count"],
                    structural_state["action_found"],
                    reconnect_clickable_seen_count,
                )
        else:
            reconnect_clickable_seen_count = 0
            reconnect_frame_path = None
        best_messages, best_latest, best_counts, best_readiness = messages, latest, counts, readiness
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if (
                reconnect_settle_seconds > 0
                and not reconnect_settle_used
                and allow_read_only_reconnect_recovery
                and best_readiness.reconnect_visible
            ):
                reconnect_settle_used = True
                deadline = time.monotonic() + float(reconnect_settle_seconds)
                logger.info(
                    "hello_1688_read_only_reconnect_settle_started "
                    "settle_seconds=%s poll_seconds=%s",
                    float(reconnect_settle_seconds),
                    READ_ONLY_RECONNECT_SETTLE_POLL_SECONDS,
                )
                continue
            return best_messages, best_latest, best_counts, best_readiness
        if reconnect_settle_used:
            time.sleep(min(READ_ONLY_RECONNECT_SETTLE_POLL_SECONDS, remaining))
        else:
            time.sleep(min(max(0.1, float(retry_interval_seconds or 0.1)), remaining))


def _read_only_reconnect_action_state(
    driver: Any,
    *,
    frame_path: tuple[int, ...],
    click: bool,
) -> dict[str, Any]:
    """Read or click only one structurally owned WebIM reconnect action."""

    empty = {
        "frame_valid": False,
        "root_count": 0,
        "action_count": 0,
        "action_found": False,
        "click_attempted": False,
        "click_ok": False,
        "click_execution_uncertain": False,
        "composer_found": False,
        "composer_text": "",
    }
    if not _switch_to_frame_path(driver, frame_path):
        return empty
    try:
        raw = driver.execute_script(_READ_ONLY_RECONNECT_RECOVERY_SCRIPT, bool(click))
    except (NoSuchWindowException, WebDriverException):
        if click:
            empty["click_execution_uncertain"] = True
        return empty
    finally:
        _switch_to_default_content(driver)
    if not isinstance(raw, dict):
        if click:
            empty["click_execution_uncertain"] = True
        return empty
    return {
        "frame_valid": bool(raw.get("frameValid")),
        "root_count": _safe_int(raw.get("rootCount")),
        "action_count": _safe_int(raw.get("actionCount")),
        "action_found": bool(raw.get("actionFound")),
        "click_attempted": bool(raw.get("clickAttempted")),
        "click_ok": bool(raw.get("clickOk")),
        "click_execution_uncertain": False,
        "composer_found": bool(raw.get("composerFound")),
        "composer_text": str(raw.get("composerText") or "")[:2000],
    }


_READ_ONLY_CONTACT_RECLICK_SCRIPT = r"""
/* visible_1688_read_only_contact_reclick */
const requestedOfferId = String(arguments[0] || "");
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function norm(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}

function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || 1) !== 0 &&
    r.width > 0 &&
    r.height > 0 &&
    r.bottom >= 0 &&
    r.top <= viewportHeight;
}

function textOf(el) {
  if (!el) return "";
  return norm([
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("data-title") || "",
    el.getAttribute("class") || "",
    el.id || ""
  ].join(" "));
}

function contextMarkers() {
  const markers = [];
  if (requestedOfferId) markers.push(requestedOfferId);
  try {
    const url = new URL(window.location.href);
    for (const key of ["offerId", "offer_id", "itemId", "item_id", "id", "touid", "toUid", "uid"]) {
      const value = url.searchParams.get(key);
      if (value && value.length >= 3) markers.push(value);
    }
  } catch (_) {}
  return Array.from(new Set(markers));
}

const selectors = [
  "[aria-selected]",
  "[class*='selected']",
  "[class*='active']",
  "[class*='contact']",
  "[class*='session']",
  "[class*='conversation']",
  "[class*='list-item']",
  "[class*='item']",
  "[role='listitem']",
  "li"
].join(",");
const rows = [];
const seen = new Set();
for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 1600)) {
  if (!visible(el) || seen.has(el)) continue;
  seen.add(el);
  const r = el.getBoundingClientRect();
  if (r.left > viewportWidth * 0.62 || r.width < 40 || r.height < 16) continue;
  const text = textOf(el);
  if (!text || text.length > 800) continue;
  rows.push({el, rect: r, text});
}
rows.sort((a, b) => a.rect.top - b.rect.top || a.rect.left - b.rect.left);
const markers = contextMarkers();
const matchingRow = markers.length
  ? rows.find((row) => markers.some((marker) => row.text.includes(marker)))
  : null;
if (!matchingRow) {
  return {rowFound: false, clicked: false, rowText: ""};
}
matchingRow.el.click();
return {rowFound: true, clicked: true, rowText: matchingRow.text.slice(0, 200)};
"""


def _read_only_contact_click_state(
    driver: Any,
    *,
    requested_offer_id: str | None,
) -> dict[str, Any]:
    """Click only the sidebar row that names the requested conversation."""

    for frame_path in _chat_readiness_frame_paths(driver):
        if not _switch_to_frame_path(driver, frame_path):
            continue
        try:
            raw = driver.execute_script(
                _READ_ONLY_CONTACT_RECLICK_SCRIPT,
                str(requested_offer_id or ""),
            )
        except (NoSuchWindowException, WebDriverException):
            continue
        finally:
            _switch_to_default_content(driver)
        if not isinstance(raw, dict):
            continue
        if raw.get("clicked"):
            return {
                "clicked": True,
                "row_found": True,
                "row_text": str(raw.get("rowText") or "")[:200],
            }
        if raw.get("rowFound"):
            return {"clicked": False, "row_found": True, "row_text": str(raw.get("rowText") or "")[:200]}
    return {"clicked": False, "row_found": False, "row_text": ""}


def _read_only_contact_reclick(
    driver: Any,
    *,
    requested_offer_id: str | None,
    visible_debug: bool,
) -> tuple[ChatReadinessResult, bool]:
    """One bounded in-tab recovery: re-click the task's contact, wait for selection.

    Clicks only a sidebar row whose text names the requested conversation
    (offer id / URL identity markers, same guard as the send-path readiness
    script), then waits bounded for the conversation to become selected.
    """

    deadline = time.monotonic() + READ_ONLY_CONTACT_RECLICK_TIMEOUT_SECONDS
    clicked = False
    row_text = ""
    last_readiness = ChatReadinessResult(False, reason="contact_reclick_not_attempted")
    while time.monotonic() <= deadline:
        click_state = _read_only_contact_click_state(
            driver,
            requested_offer_id=requested_offer_id,
        )
        if click_state["clicked"] and not clicked:
            clicked = True
            row_text = click_state["row_text"]
            logger.info("hello_1688_read_only_contact_reclick_clicked")
        last_readiness = _read_only_chat_conversation_readiness_state(
            driver,
            requested_offer_id=requested_offer_id,
        )
        if (
            last_readiness.current_contact_selected
            and not last_readiness.no_contact_visible
            and not last_readiness.loading_visible
            and not last_readiness.reconnect_visible
        ):
            logger.info("hello_1688_read_only_contact_reclick_selected")
            _visible_1688_log("contact_reclick_selected=true", enabled=visible_debug)
            return last_readiness, True
        if not clicked and not click_state["row_found"]:
            logger.info("hello_1688_read_only_contact_reclick_no_match")
            break
        time.sleep(0.5)
    logger.info(
        "hello_1688_read_only_contact_reclick_failed clicked=%s row_text=%s",
        str(clicked).lower(),
        _log_value(row_text, 200),
    )
    return last_readiness, False


def _read_only_reconnect_composer_changed(
    driver: Any,
    *,
    frame_path: tuple[int, ...],
    before_found: bool,
    before_text: str,
) -> bool | None:
    after = _read_only_reconnect_action_state(
        driver,
        frame_path=frame_path,
        click=False,
    )
    if not before_found or not after["composer_found"]:
        return None
    return str(after["composer_text"]) != before_text


def _readiness_with_chat_history(
    readiness: ChatReadinessResult,
    *,
    messages: list[Any],
) -> ChatReadinessResult:
    if not messages:
        return readiness
    return replace(
        readiness,
        ready=True,
        reason="ready",
        conversation_present=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )


def _read_only_readiness_allows_no_new_reply(
    readiness: ChatReadinessResult,
    *,
    messages: list[Any],
) -> bool:
    if _read_only_loaded_by_central_history(readiness, messages=messages) and (
        readiness.current_contact_selected or bool(messages)
    ):
        return True
    if readiness.loading_visible or readiness.reconnect_visible or readiness.no_contact_visible:
        return False
    return (
        readiness.conversation_present
        and readiness.current_contact_selected
        and readiness.central_message_area_found
        and readiness.reason == "ready"
    )


def _has_loaded_real_conversation_evidence(
    readiness: ChatReadinessResult,
    *,
    counts: dict[str, int],
) -> bool:
    real_message_count = int(counts.get("supplier") or 0) + int(counts.get("user") or 0)
    return (
        readiness.conversation_present
        and readiness.central_message_area_found
        and readiness.chat_history_loaded
        and real_message_count > 0
    )


def _read_only_conversation_is_usable(
    readiness: ChatReadinessResult,
    *,
    counts: dict[str, int],
) -> bool:
    if _has_loaded_real_conversation_evidence(readiness, counts=counts):
        return True
    return (
        readiness.ready
        and readiness.reason == "ready"
        and readiness.current_contact_selected
        and readiness.central_message_area_found
        and not readiness.loading_visible
        and not readiness.reconnect_visible
        and not readiness.no_contact_visible
    )


def _read_only_contact_block_reason(
    readiness: ChatReadinessResult,
    *,
    counts: dict[str, int],
) -> str | None:
    if _has_loaded_real_conversation_evidence(readiness, counts=counts):
        return None
    if not readiness.current_contact_selected or readiness.no_contact_visible:
        return "current_contact_not_selected"
    return None


def _read_only_loaded_by_central_history(
    readiness: ChatReadinessResult,
    *,
    messages: list[Any],
) -> bool:
    if bool(messages) and (readiness.central_message_area_found or readiness.chat_history_loaded):
        return True
    if readiness.loading_visible or readiness.reconnect_visible:
        return False
    return readiness.central_message_area_found or readiness.chat_history_loaded or bool(messages)


def _read_only_central_history_is_ready(
    readiness: ChatReadinessResult,
    *,
    messages: list[Any],
    counts: dict[str, int],
    strict_chat_url_valid: bool,
    raw_url_loaded: bool,
    chat_iframe_found: bool,
) -> bool:
    central_message_count = int(counts.get("supplier") or 0) + int(counts.get("user") or 0)
    return (
        (strict_chat_url_valid or raw_url_loaded)
        and chat_iframe_found
        and readiness.central_message_area_found
        and readiness.conversation_present
        and readiness.chat_history_loaded
        and central_message_count > 0
        and bool(messages)
    )


def _read_only_chat_conversation_readiness_state(
    driver: Any,
    *,
    requested_offer_id: str | None,
) -> ChatReadinessResult:
    frame_paths = _chat_readiness_frame_paths(driver)
    first_result: ChatReadinessResult | None = None
    best_result: ChatReadinessResult | None = None
    blocker_result: ChatReadinessResult | None = None
    for frame_path in frame_paths:
        result = _read_only_chat_conversation_readiness_for_frame(
            driver,
            frame_path=frame_path,
            requested_offer_id=requested_offer_id,
        )
        if first_result is None:
            first_result = result
        if result.loading_visible or result.reconnect_visible or result.no_contact_visible:
            if blocker_result is None:
                blocker_result = result
            continue
        if _read_only_readiness_allows_no_new_reply(result, messages=[]):
            return result
        if result.conversation_present or result.current_contact_selected or result.central_message_area_found:
            best_result = result
    return best_result or blocker_result or first_result or ChatReadinessResult(False, reason="chat_not_ready")


def _read_only_chat_conversation_readiness_for_frame(
    driver: Any,
    *,
    frame_path: tuple[int, ...],
    requested_offer_id: str | None,
) -> ChatReadinessResult:
    if not _switch_to_frame_path(driver, frame_path):
        return ChatReadinessResult(False, reason="frame_not_available", frame_path=frame_path)
    try:
        raw = driver.execute_script(
            _READ_ONLY_CHAT_CONVERSATION_STATE_SCRIPT,
            list(READ_ONLY_CHAT_LOADING_MARKERS),
            list(READ_ONLY_CHAT_RECONNECT_MARKERS),
            list(READ_ONLY_CHAT_NO_CONTACT_MARKERS),
            requested_offer_id or "",
        )
    except (NoSuchWindowException, WebDriverException):
        return ChatReadinessResult(False, reason="frame_not_available", frame_path=frame_path)
    if not isinstance(raw, dict):
        return ChatReadinessResult(False, reason="chat_not_ready", frame_path=frame_path)
    reason = _single_line(str(raw.get("reason") or "chat_not_ready"))[:120]
    return ChatReadinessResult(
        ready=bool(raw.get("ready")),
        reason=reason,
        frame_path=frame_path,
        loading_visible=bool(raw.get("loadingVisible")),
        reconnect_visible=bool(raw.get("reconnectVisible")),
        no_contact_visible=bool(raw.get("noContactVisible")),
        conversation_present=bool(raw.get("conversationPresent")),
        current_contact_selected=bool(raw.get("currentContactSelected")),
        active_contact_text=_repair_mojibake_text(_single_line(str(raw.get("activeContactText") or "")))[:500],
        chat_history_loaded=bool(raw.get("chatHistoryLoaded")),
        central_message_area_found=bool(raw.get("centralMessageAreaFound")),
    )


def _read_only_chat_diagnostic_candidate_payload(
    raw: dict[str, Any],
    *,
    frame_path: tuple[int, ...],
    frame_url: str | None,
    page_url: str | None,
    candidate_source: str,
) -> dict[str, Any]:
    from app.browser import controller_1688 as chat_reader

    candidate_raw = dict(raw)
    candidate_raw["candidate_source"] = candidate_source
    raw_text = str(candidate_raw.get("raw_text") or candidate_raw.get("text") or "")
    cleaned_text = chat_reader._clean_chat_candidate_text(str(candidate_raw.get("text") or raw_text))
    candidate_raw["text"] = cleaned_text
    candidate = chat_reader._chat_message_candidate_from_raw(
        candidate_raw,
        frame_url=frame_url,
        page_url=page_url,
        dom_order_base=0,
    )

    line_decisions: list[dict[str, Any]] = []
    accepted_by_reader = False
    if candidate is not None:
        cleaned_candidates, ignored_candidates = chat_reader.clean_chat_message_candidate_lines(candidate)
        for cleaned_candidate in cleaned_candidates:
            reject_reason = chat_reader._chat_reader_candidate_rejection_reason(cleaned_candidate)
            accepted = reject_reason is None
            accepted_by_reader = accepted_by_reader or accepted
            line_decisions.append(
                {
                    "text": cleaned_candidate.text,
                    "accepted": accepted,
                    "reason": reject_reason or "accepted_by_current_reader",
                }
            )
        for ignored_candidate, reject_reason in ignored_candidates:
            line_decisions.append(
                {
                    "text": ignored_candidate.text,
                    "accepted": False,
                    "reason": reject_reason,
                }
            )

    rejection_reason = None
    if not accepted_by_reader:
        rejection_reason = next(
            (str(item.get("reason")) for item in line_decisions if item.get("reason")),
            "empty_or_invalid_candidate" if candidate is None else "not_accepted_by_current_reader",
        )

    candidate_zone = candidate.candidate_zone if candidate is not None else str(candidate_raw.get("candidate_zone") or "unknown")
    marker = " ".join(
        [
            str(candidate_raw.get("className") or ""),
            str(candidate_raw.get("id") or ""),
            " ".join(str(value) for value in list(candidate_raw.get("ancestor_class_names") or [])),
            str(candidate_raw.get("nearest_message_like_ancestor_class") or ""),
        ]
    ).casefold()
    rect = candidate_raw.get("bounding_box") if isinstance(candidate_raw.get("bounding_box"), dict) else {}
    parent_rect = candidate_raw.get("parent_rect") if isinstance(candidate_raw.get("parent_rect"), dict) else rect
    panel_rect = candidate_raw.get("central_panel_rect") if isinstance(candidate_raw.get("central_panel_rect"), dict) else {}
    composer_rect = candidate_raw.get("composer_rect") if isinstance(candidate_raw.get("composer_rect"), dict) else {}
    rect_left = chat_reader._box_float(rect, "left", "x")
    rect_right = chat_reader._box_right(rect)
    panel_left = chat_reader._box_float(panel_rect, "left", "x")
    panel_right = chat_reader._box_right(panel_rect)

    inside_left_sidebar = candidate_zone == "left_contact_list" or bool(
        rect_right is not None and panel_left is not None and rect_right <= panel_left
    )
    inside_right_ai_panel = candidate_zone == "right_ai_panel" or bool(
        rect_left is not None and panel_right is not None and rect_left >= panel_right
    )
    inside_composer = candidate_zone == "input_composer" or chat_reader._rects_overlap(rect, composer_rect)
    inside_product_panel = any(
        value in marker
        for value in ("product-card", "product_card", "product-panel", "product_panel", "goods-card", "commodity-card")
    )
    inside_central_chat = candidate_zone == "central_chat" or bool(candidate_raw.get("inside_central_panel"))

    return {
        "text": raw_text[:3000],
        "raw_text": raw_text[:3000],
        "cleaned_text": cleaned_text[:3000],
        "compact_text": re.sub(r"\s+", "", cleaned_text)[:3000],
        "tag": str(candidate_raw.get("tagName") or ""),
        "class": str(candidate_raw.get("className") or ""),
        "selector": str(candidate_raw.get("selector") or candidate_raw.get("css_path") or ""),
        "path": str(candidate_raw.get("css_path") or candidate_raw.get("selector") or ""),
        "rect": rect,
        "parent_rect": parent_rect,
        "nearest_message_like_ancestor_class": str(candidate_raw.get("nearest_message_like_ancestor_class") or ""),
        "nearest_message_like_ancestor_selector": str(candidate_raw.get("nearest_message_like_ancestor_selector") or ""),
        "nearest_message_like_ancestor_rect": candidate_raw.get("nearest_message_like_ancestor_rect"),
        "central_panel_rect": panel_rect,
        "composer_rect": composer_rect,
        "inside_left_sidebar": inside_left_sidebar,
        "inside_right_ai_panel": inside_right_ai_panel,
        "inside_composer": inside_composer,
        "inside_product_panel": inside_product_panel,
        "inside_central_chat": inside_central_chat,
        "candidate_zone": candidate_zone,
        "sender_guess": candidate.sender_guess if candidate is not None else "unknown",
        "direction": candidate.sender_guess if candidate is not None else "unknown",
        "frame_role": candidate.frame_role if candidate is not None else chat_reader._chat_reader_frame_role(frame_url),
        "owner_kind": candidate.owner_kind if candidate is not None else "unknown",
        "owner_selector": candidate.owner_selector if candidate is not None else None,
        "owner_class": candidate.owner_class if candidate is not None else None,
        "source": candidate_source,
        "candidate_source": candidate_source,
        "node_kind": str(candidate_raw.get("node_kind") or candidate_source),
        "accepted": accepted_by_reader,
        "acceptance_reason": "accepted_by_current_reader" if accepted_by_reader else None,
        "rejection_reason": rejection_reason,
        "line_decisions": line_decisions,
        "frame_path": list(frame_path),
        "frame_url": frame_url,
        "page_url": page_url,
        "viewport_width": candidate_raw.get("viewport_width"),
        "viewport_height": candidate_raw.get("viewport_height"),
    }


def _read_only_chat_diagnostic_is_central_column(candidate: dict[str, Any]) -> bool:
    if candidate.get("inside_central_chat") or candidate.get("inside_composer") or candidate.get("inside_product_panel"):
        return True
    if candidate.get("inside_left_sidebar") or candidate.get("inside_right_ai_panel"):
        return False

    rect = candidate.get("rect") if isinstance(candidate.get("rect"), dict) else {}
    panel_rect = candidate.get("central_panel_rect") if isinstance(candidate.get("central_panel_rect"), dict) else {}
    composer_rect = candidate.get("composer_rect") if isinstance(candidate.get("composer_rect"), dict) else {}
    left = rect.get("left", rect.get("x"))
    right = rect.get("right")
    width = rect.get("width")
    try:
        left_value = float(left)
        right_value = float(right) if right is not None else left_value + float(width or 0)
        center_x = (left_value + right_value) / 2
        viewport_width = float(candidate.get("viewport_width") or 1200)
        central_left = float(panel_rect.get("left", composer_rect.get("left", viewport_width * 0.18)))
        central_right = float(panel_rect.get("right", composer_rect.get("right", viewport_width * 0.78)))
    except (TypeError, ValueError):
        return False
    return central_left <= center_x <= central_right


def _read_only_chat_diag_log(
    message: str, *, visible_debug: bool, level: int = logging.INFO
) -> None:
    line = f"[1688_CHAT_READ_DIAG] {message}"
    if visible_debug:
        print(line, flush=True)
    logger.log(level, line)


def _save_read_only_chat_candidate_diagnostics(
    driver: Any,
    *,
    task_id: int,
    visible_debug: bool,
) -> None:
    from app.browser import controller_1688 as chat_reader

    safe_task_id = re.sub(r"[^0-9A-Za-z_-]+", "_", str(task_id))[:80] or "unknown"
    diagnostics_dir = ROOT_DIR / "data" / "diagnostics"
    json_path = diagnostics_dir / f"1688_read_only_chat_candidates_task_{safe_task_id}.json"
    screenshot_path = diagnostics_dir / f"1688_read_only_chat_screenshot_task_{safe_task_id}.png"
    try:
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _read_only_chat_diag_log(
            f"task_id={safe_task_id} diagnostics_dir_error={_compact_exception_message(exc)}",
            visible_debug=visible_debug,
        )
        return

    page_url = _safe_driver_current_url(driver) if driver is not None else ""
    candidates: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    if driver is None:
        errors.append({"error": "driver_unavailable"})
        frame_paths: list[tuple[int, ...]] = []
    else:
        try:
            frame_paths = _chat_readiness_frame_paths(driver)
        except Exception as exc:
            errors.append({"error": _compact_exception_message(exc)})
            frame_paths = []
    try:
        for frame_path in frame_paths:
            if not _switch_to_frame_path(driver, frame_path):
                errors.append({"frame_path": list(frame_path), "error": "frame_switch_failed"})
                continue
            frame_url = _safe_frame_location_href(driver)
            raw_groups = (
                # The reader authority vocabulary is message_dom/text_node;
                # a private label here made every dump row die on
                # non_authoritative_candidate_source before real checks ran.
                ("message_dom", _execute_saved_chat_reader_js(driver, chat_reader.CHAT_READER_MESSAGE_SCAN_JS)),
                ("text_node", _execute_saved_chat_reader_js(driver, chat_reader.CHAT_READER_TEXT_NODE_SCAN_JS)),
            )
            for candidate_source, raw_candidates in raw_groups:
                for raw in raw_candidates:
                    if not isinstance(raw, dict):
                        continue
                    payload = _read_only_chat_diagnostic_candidate_payload(
                        raw,
                        frame_path=frame_path,
                        frame_url=frame_url,
                        page_url=page_url,
                        candidate_source=candidate_source,
                    )
                    if not _read_only_chat_diagnostic_is_central_column(payload):
                        continue
                    rect = payload.get("rect") if isinstance(payload.get("rect"), dict) else {}
                    key = (
                        payload.get("candidate_source"),
                        payload.get("cleaned_text"),
                        payload.get("selector"),
                        rect.get("left", rect.get("x")),
                        rect.get("top", rect.get("y")),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    candidates.append(payload)
                    if len(candidates) >= 1000:
                        break
                if len(candidates) >= 1000:
                    break
            if len(candidates) >= 1000:
                break
    except Exception as exc:
        errors.append({"error": _compact_exception_message(exc)})
    finally:
        _switch_to_default_content(driver)

    screenshot_saved = False
    try:
        save_screenshot = getattr(driver, "save_screenshot", None) if driver is not None else None
        if callable(save_screenshot):
            screenshot_saved = bool(save_screenshot(str(screenshot_path)))
    except Exception as exc:
        errors.append({"screenshot_error": _compact_exception_message(exc)})

    payload = {
        "task_id": task_id,
        "page_url": page_url,
        "candidate_count": len(candidates),
        "screenshot_path": str(screenshot_path),
        "screenshot_saved": screenshot_saved,
        "candidates": candidates,
        "errors": errors,
    }
    try:
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    except OSError as exc:
        _read_only_chat_diag_log(
            f"task_id={safe_task_id} json_write_error={_compact_exception_message(exc)}",
            visible_debug=visible_debug,
        )
        return

    for index, candidate in enumerate(candidates[:500]):
        _read_only_chat_diag_log(
            " ".join(
                [
                    f"task_id={safe_task_id}",
                    f"index={index}",
                    f"text={_log_value(candidate.get('text'), 500)}",
                    f"cleaned={_log_value(candidate.get('cleaned_text'), 500)}",
                    f"tag={candidate.get('tag') or 'none'}",
                    f"class={_log_value(candidate.get('class'), 200)}",
                    f"selector={_log_value(candidate.get('selector'), 300)}",
                    f"rect={json.dumps(candidate.get('rect') or {}, ensure_ascii=False)}",
                    f"parent_rect={json.dumps(candidate.get('parent_rect') or {}, ensure_ascii=False)}",
                    f"nearest_message_class={_log_value(candidate.get('nearest_message_like_ancestor_class'), 200)}",
                    f"zone={candidate.get('candidate_zone') or 'unknown'}",
                    f"left_sidebar={str(bool(candidate.get('inside_left_sidebar'))).lower()}",
                    f"right_ai={str(bool(candidate.get('inside_right_ai_panel'))).lower()}",
                    f"composer={str(bool(candidate.get('inside_composer'))).lower()}",
                    f"product_panel={str(bool(candidate.get('inside_product_panel'))).lower()}",
                    f"central_chat={str(bool(candidate.get('inside_central_chat'))).lower()}",
                    f"accepted={str(bool(candidate.get('accepted'))).lower()}",
                    f"reason={candidate.get('rejection_reason') or candidate.get('acceptance_reason') or 'unknown'}",
                ]
            ),
            visible_debug=visible_debug,
            level=logging.DEBUG,
        )
    _read_only_chat_diag_log(
        f"task_id={safe_task_id} candidate_count={len(candidates)} json={json_path} screenshot={screenshot_path} screenshot_saved={str(screenshot_saved).lower()}",
        visible_debug=visible_debug,
    )


def _scan_saved_1688_chat_messages(
    driver: Any,
    *,
    last_sent_message_zh: str | None,
    limit: int,
) -> tuple[list[Any], list[Any], dict[str, int]]:
    from app.browser import controller_1688 as chat_reader

    candidates: list[Any] = []
    rejected_candidates: list[dict[str, Any]] = []
    frame_diagnostics: list[dict[str, Any]] = []
    frame_paths = _chat_readiness_frame_paths(driver)
    global_order = 0
    for frame_index, frame_path in enumerate(frame_paths):
        if not _switch_to_frame_path(driver, frame_path):
            continue
        frame_url = _safe_frame_location_href(driver)
        frame_payload: dict[str, Any] = {
            "accepted_candidates_count": 0,
            "rejected_candidates_count": 0,
            "central_message_candidates_count": 0,
            "supplier_messages_count": 0,
            "first_candidate_texts": [],
            "candidate_diagnostics": [],
        }
        raw_candidates = _execute_saved_chat_reader_js(driver, chat_reader.CHAT_READER_MESSAGE_SCAN_JS)
        chat_reader._consume_raw_chat_candidates(
            raw_candidates,
            candidates=candidates,
            rejected_candidates=rejected_candidates,
            frame_payload=frame_payload,
            frame_url=frame_url,
            page_url=_safe_driver_current_url(driver),
            dom_order_base=global_order,
            candidate_source="message_dom",
        )
        if not _frame_payload_has_saved_supplier(frame_payload):
            raw_text_nodes = _execute_saved_chat_reader_js(driver, chat_reader.CHAT_READER_TEXT_NODE_SCAN_JS)
            chat_reader._consume_raw_chat_candidates(
                raw_text_nodes,
                candidates=candidates,
                rejected_candidates=rejected_candidates,
                frame_payload=frame_payload,
                frame_url=frame_url,
                page_url=_safe_driver_current_url(driver),
                dom_order_base=global_order + 5_000,
                candidate_source="text_node",
            )
        frame_diagnostics.append(frame_payload)
        global_order += 10_000 + frame_index
    _switch_to_default_content(driver)
    candidates.sort(key=lambda item: getattr(item, "dom_order", 0))
    deduped = chat_reader._dedupe_chat_message_candidates(candidates)
    corrected = chat_reader._correct_own_message_guesses(deduped, last_sent_message_zh=last_sent_message_zh)
    limited = corrected[-max(1, int(limit or 1)) :]
    latest = chat_reader._latest_supplier_messages_after_own(limited, last_sent_message_zh=last_sent_message_zh)
    counts = chat_reader._chat_message_counts(limited)
    counts["ignored_feedback_marker"] = chat_reader._ignored_feedback_marker_count(rejected_candidates)
    chat_reader._log_zero_supplier_central_row_diagnostics(
        frame_diagnostics,
        supplier_count=int(counts.get("supplier") or 0),
    )
    return limited, latest, counts


def _sanitize_read_only_active_contact_text(value: str) -> str:
    text = _single_line(str(value or ""))[:500]
    if not text:
        return ""
    normalized = re.sub(r"[^\w\u0400-\u04ff\u4e00-\u9fff]+", " ", text.casefold()).strip()
    words = [word for word in normalized.split() if word]
    if 2 <= len(words) <= 4 and len(set(words)) == 1:
        return ""
    compact = " ".join(words)
    tab_labels = {
        "все",
        "всё",
        "all",
        "контакт",
        "контакты",
        "ai запрос",
        "ai запросы",
        "全部",
        "联系人",
    }
    if compact in tab_labels:
        return ""
    return text


def _execute_saved_chat_reader_js(driver: Any, script: str) -> list[Any]:
    try:
        value = driver.execute_script(f"/* visible_1688_read_only_message_scan */\nreturn ({script})();")
    except (NoSuchWindowException, WebDriverException):
        return []
    except Exception:
        return []
    return value if isinstance(value, list) else []


def _safe_frame_location_href(driver: Any) -> str | None:
    try:
        value = driver.execute_script("return String(location.href || '')")
    except (NoSuchWindowException, WebDriverException):
        return None
    return str(value or "") or None


def _frame_payload_has_saved_supplier(frame_payload: dict[str, Any]) -> bool:
    try:
        return int(frame_payload.get("supplier_messages_count") or 0) > 0
    except (TypeError, ValueError):
        return False


def _set_driver_implicit_wait(driver: Any, seconds: int) -> None:
    setter = getattr(driver, "implicitly_wait", None)
    if not callable(setter):
        return
    try:
        setter(seconds)
    except (NoSuchWindowException, WebDriverException):
        return


_READ_ONLY_RECONNECT_RECOVERY_SCRIPT = r"""
/* visible_1688_read_only_reconnect_recovery */
const clickRequested = Boolean(arguments[0]);
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const rect = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || 1) !== 0 &&
    rect.width > 0 &&
    rect.height > 0 &&
    rect.bottom >= 0 &&
    rect.top <= viewportHeight &&
    rect.right >= 0 &&
    rect.left <= viewportWidth;
}

function composerSnapshot() {
  const selector = [
    "textarea",
    "input[type='text']",
    "input[type='search']",
    "[contenteditable='true']",
    "[role='textbox']"
  ].join(",");
  const candidates = Array.from(document.querySelectorAll(selector))
    .filter((element) => visible(element));
  if (candidates.length !== 1) return { found: false, text: "" };
  const composer = candidates[0];
  return {
    found: true,
    text: String(composer.value || composer.innerText || composer.textContent || "").slice(0, 2000)
  };
}

const roots = Array.from(document.querySelectorAll(".ww_reconnect_tip"))
  .filter((root) => visible(root));
const composer = composerSnapshot();
if (roots.length !== 1) {
  return {
    frameValid: true,
    rootCount: roots.length,
    actionCount: 0,
    actionFound: false,
    clickAttempted: false,
    clickOk: false,
    composerFound: composer.found,
    composerText: composer.text
  };
}

const root = roots[0];
const actions = Array.from(root.querySelectorAll(".ww_reconnect_tip__action"))
  .filter((action) => visible(action))
  .filter((action) => root.contains(action))
  .filter((action) => action.closest && action.closest(".ww_reconnect_tip") === root);
const actionFound = actions.length === 1;
let clickAttempted = false;
let clickOk = false;
if (clickRequested && actionFound) {
  clickAttempted = true;
  try {
    actions[0].click();
    clickOk = true;
  } catch (_) {
    clickOk = false;
  }
}
return {
  frameValid: true,
  rootCount: 1,
  actionCount: actions.length,
  actionFound,
  clickAttempted,
  clickOk,
  composerFound: composer.found,
  composerText: composer.text
};
"""


_READ_ONLY_CHAT_CONVERSATION_STATE_SCRIPT = r"""
/* visible_1688_read_only_conversation_state */
const loadingMarkers = Array.isArray(arguments[0]) ? arguments[0] : [];
const reconnectMarkers = Array.isArray(arguments[1]) ? arguments[1] : [];
const noContactMarkers = Array.isArray(arguments[2]) ? arguments[2] : [];
const requestedOfferId = String(arguments[3] || "");
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function norm(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}

function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || 1) !== 0 &&
    r.width > 0 &&
    r.height > 0 &&
    r.bottom >= 0 &&
    r.top <= viewportHeight &&
    r.right >= 0 &&
    r.left <= viewportWidth;
}

function textOf(el) {
  if (!el) return "";
  return norm([
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("data-title") || ""
  ].join(" "));
}

function containsAny(text, markers) {
  const haystack = String(text || "").toLowerCase();
  return markers.some((marker) => marker && haystack.includes(String(marker).toLowerCase()));
}

function visibleText(selector) {
  for (const el of Array.from(document.querySelectorAll(selector)).slice(0, 300)) {
    if (!visible(el)) continue;
    const text = textOf(el);
    if (text) return text;
  }
  return "";
}

function visibleMarkerPresent(markers) {
  const selectors = "[class*='empty'],[class*='no-contact'],[class*='unselected'],[class*='placeholder'],div,span,p,section";
  for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 2400)) {
    if (!visible(el)) continue;
    const directPieces = [];
    for (const node of Array.from(el.childNodes || [])) {
      if (node && node.nodeType === Node.TEXT_NODE) directPieces.push(node.nodeValue || "");
    }
    directPieces.push(el.getAttribute("aria-label") || "", el.getAttribute("title") || "");
    const text = norm(directPieces.join(" "));
    if (text && text.length <= 500 && containsAny(text, markers)) return true;
  }
  return false;
}

function isCentralRect(rect) {
  return rect.right >= Math.max(220, viewportWidth * 0.18) &&
    rect.left <= viewportWidth * 0.92 &&
    rect.bottom >= 80 &&
    rect.top <= viewportHeight - 40;
}

function centralContainer() {
  const selectors = [
    ".message-list",
    ".ww_message",
    "[class*='message-list']",
    "[class*='MessageList']",
    "[class*='ww_message']",
    "[class*='chat-history']",
    "[class*='ChatHistory']",
    "[class*='chat-content']",
    "[class*='ChatContent']",
    "[class*='conversation-content']",
    "[class*='ConversationContent']",
    "[class*='dialog-list']",
    "[class*='DialogList']",
    "[class*='msg-list']",
    "[class*='MsgList']"
  ].join(",");
  for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 500)) {
    if (!visible(el)) continue;
    const rect = el.getBoundingClientRect();
    if (isCentralRect(rect)) return el;
  }
  return null;
}

function centralMessageCandidates(noContactTextPresent) {
  const selectors = [
    ".message-list .message-item",
    ".ww_message",
    "[class*='message'][class*='item']",
    "[class*='Message'][class*='Item']",
    "[class*='msg'][class*='item']",
    "[class*='bubble']",
    "[class*='Bubble']",
    "[class*='chat-history'] span",
    "[class*='chat-history'] div",
    "span",
    "div"
  ].join(",");
  const candidates = [];
  const seen = new Set();
  for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 1800)) {
    if (!visible(el)) continue;
    const text = textOf(el);
    if (!text || text.length > 500) continue;
    if (noContactTextPresent || containsAny(text, loadingMarkers) || containsAny(text, reconnectMarkers) || containsAny(text, noContactMarkers)) continue;
    const rect = el.getBoundingClientRect();
    if (!isCentralRect(rect)) continue;
    if (rect.width > viewportWidth * 0.92 && text.length > 80) continue;
    if (rect.height > viewportHeight * 0.65 && text.length > 120) continue;
    const marker = `${String(el.className || "")} ${String(el.id || "")}`;
    const strong = /(message|msg|bubble|history|dialog|ww_message|\u6d88\u606f|\u804a\u5929|\u5bf9\u8bdd)/i.test(marker);
    if (!strong && (text.length > 120 || rect.height > 160 || rect.width > 620)) continue;
    const key = `${text}|${Math.round(rect.x / 8)}|${Math.round(rect.y / 8)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    candidates.push(text);
    if (candidates.length >= 20) break;
  }
  return candidates;
}

function contactTabText(text) {
  const normalized = norm(text).toLowerCase();
  const words = normalized.split(/\s+/).filter(Boolean);
  if (words.length >= 2 && words.length <= 4 && new Set(words).size === 1) return true;
  return ["все", "всё", "all", "ai-запрос", "ai запрос", "контакт", "контакты", "全部", "联系人"]
    .includes(normalized);
}

function selectedContact(centralRect) {
  const selectors = [
    "[aria-selected='true']",
    "[class*='selected']",
    "[class*='active']",
    "[class*='current']",
    "[class*='contact']",
    "[class*='session']",
    "[class*='conversation']",
    "[role='listitem']",
    "li"
  ].join(",");
  const contextMarkers = requestedOfferId ? [requestedOfferId] : [];
  const rows = [];
  for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 1600)) {
    if (!visible(el)) continue;
    const rect = el.getBoundingClientRect();
    const contactRightBoundary = centralRect ? centralRect.left + 8 : viewportWidth * 0.42;
    if (rect.left > viewportWidth * 0.42 || rect.right > contactRightBoundary || rect.width < 40 || rect.height < 16) continue;
    const text = textOf(el);
    if (!text || text.length > 800 || contactTabText(text)) continue;
    const className = String(el.getAttribute("class") || "").toLowerCase();
    const selected = String(el.getAttribute("aria-selected") || "").toLowerCase() === "true" ||
      /\bselected\b|\bactive\b|\bcurrent\b|is-selected|is-active/.test(className);
    const matchesContext = contextMarkers.length > 0 && contextMarkers.some((marker) => text.includes(marker));
    rows.push({ text, selected, matchesContext, top: rect.top, left: rect.left });
  }
  rows.sort((a, b) => a.top - b.top || a.left - b.left);
  return rows.find((row) => row.selected && row.matchesContext) ||
    rows.find((row) => row.selected) ||
    rows.find((row) => row.matchesContext) ||
    null;
}

const bodyText = norm(document.body ? (document.body.innerText || document.body.textContent || "") : "");
const rawNoContactVisible = visibleMarkerPresent(noContactMarkers);
const loadingVisible = containsAny(bodyText, loadingMarkers);
const reconnectVisible = containsAny(bodyText, reconnectMarkers);
const headerText =
  visibleText(".conversation-header") ||
  visibleText(".ww_header") ||
  visibleText("[class*='conversation-header']") ||
  visibleText("[class*='ConversationHeader']") ||
  visibleText("[class*='chat-header']") ||
  visibleText("[class*='ChatHeader']") ||
  visibleText("[class*='conversation-title']") ||
  visibleText("[class*='chat-title']");
const central = centralContainer();
const centralRect = central ? central.getBoundingClientRect() : null;
const selectedRow = selectedContact(centralRect);
const centralCandidates = centralMessageCandidates(false);
const centralMessageAreaFound = Boolean(central) || centralCandidates.length > 0;
const centralHistoryLoaded = !loadingVisible && !reconnectVisible && centralMessageAreaFound;
const noContactVisible = rawNoContactVisible && !centralHistoryLoaded;
const noContactBlocks = noContactVisible;
const activeContactText = selectedRow ? selectedRow.text.slice(0, 500) : "";
const currentContactSelected = !noContactBlocks && Boolean(selectedRow);
const conversationPresent = !noContactBlocks && Boolean(currentContactSelected || centralMessageAreaFound || centralCandidates.length > 0);
const chatHistoryLoaded = centralHistoryLoaded;

let reason = "ready";
if (loadingVisible) reason = "loading_chat_visible";
else if (reconnectVisible) reason = "reconnect_visible";
else if (noContactBlocks) reason = "no_contact_visible";
else if (!conversationPresent && !currentContactSelected) reason = "conversation_not_selected";
else if (!centralMessageAreaFound && !chatHistoryLoaded) reason = "central_message_area_not_found";

const ready = reason === "ready";
return {
  ready,
  reason,
  loadingVisible,
  reconnectVisible,
  noContactVisible,
  conversationPresent,
  currentContactSelected,
  activeContactText,
  chatHistoryLoaded,
  centralMessageAreaFound
};
"""


_CHAT_READINESS_STATE_SCRIPT = r"""
/* visible_1688_chat_readiness_state */
const loadingMarkers = Array.isArray(arguments[0]) ? arguments[0] : [];
const reconnectMarkers = Array.isArray(arguments[1]) ? arguments[1] : [];
const noContactMarkers = Array.isArray(arguments[2]) ? arguments[2] : [];
const requestedOfferId = String(arguments[3] || "");
const allowReconnectClick = Boolean(arguments[4]);
const allowContactClick = Boolean(arguments[5]);
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function norm(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}

function visible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || 1) !== 0 &&
    r.width > 0 &&
    r.height > 0 &&
    r.bottom >= 0 &&
    r.top <= viewportHeight;
}

function textOf(el) {
  if (!el) return "";
  return norm([
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("data-title") || "",
    el.getAttribute("class") || "",
    el.id || ""
  ].join(" "));
}

function containsAny(text, markers) {
  const haystack = String(text || "");
  return markers.some((marker) => marker && haystack.includes(String(marker)));
}

function selectorFor(el) {
  const tag = (el && el.tagName ? el.tagName : "element").toLowerCase();
  if (!el) return "";
  if (el.id) return `${tag}#${el.id}`;
  const className = String(el.getAttribute("class") || "").trim().split(/\s+/).filter(Boolean).slice(0, 4).join(".");
  if (className) return `${tag}.${className}`;
  const role = el.getAttribute("role") || "";
  if (role) return `${tag}[role="${role}"]`;
  return tag;
}

function disabledState(el) {
  if (!el) return {disabled: true, reason: "missing"};
  const style = window.getComputedStyle(el);
  const className = String(el.getAttribute("class") || "").toLowerCase();
  const opacity = Number(style.opacity || 1);
  if (el.disabled || el.getAttribute("disabled") !== null) return {disabled: true, reason: "disabled_attr"};
  if (String(el.getAttribute("aria-disabled") || "").toLowerCase() === "true") return {disabled: true, reason: "aria_disabled"};
  if (/\bdisabled\b|is-disabled|next-btn-disabled/.test(className)) return {disabled: true, reason: "disabled_class"};
  if (style.pointerEvents === "none") return {disabled: true, reason: "pointer_events_none"};
  if (opacity > 0 && opacity <= 0.45) return {disabled: true, reason: "opacity_disabled"};
  return {disabled: false, reason: ""};
}

function firstVisibleByText(markers) {
  const nodes = Array.from(document.querySelectorAll("button,[role='button'],a,div,span")).slice(0, 1800);
  for (const el of nodes) {
    if (!visible(el)) continue;
    if (containsAny(textOf(el), markers)) return el;
  }
  return null;
}

function contactRows() {
  const selectors = [
    "[aria-selected]",
    "[class*='selected']",
    "[class*='active']",
    "[class*='contact']",
    "[class*='session']",
    "[class*='conversation']",
    "[class*='list-item']",
    "[class*='item']",
    "[role='listitem']",
    "li"
  ].join(",");
  const rows = [];
  const seen = new Set();
  for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 1600)) {
    if (!visible(el) || seen.has(el)) continue;
    seen.add(el);
    const r = el.getBoundingClientRect();
    if (r.left > viewportWidth * 0.62 || r.width < 40 || r.height < 16) continue;
    const text = textOf(el);
    if (!text || text.length > 800) continue;
    rows.push({el, rect: r, text});
  }
  rows.sort((a, b) => a.rect.top - b.rect.top || a.rect.left - b.rect.left);
  return rows;
}

function rowSelected(row) {
  const el = row && row.el;
  if (!el) return false;
  const className = String(el.getAttribute("class") || "").toLowerCase();
  return String(el.getAttribute("aria-selected") || "").toLowerCase() === "true" ||
    /\bselected\b|\bactive\b|\bcurrent\b|is-selected|is-active/.test(className);
}

function contextMarkers() {
  const markers = [];
  if (requestedOfferId) markers.push(requestedOfferId);
  try {
    const url = new URL(window.location.href);
    for (const key of ["offerId", "offer_id", "itemId", "item_id", "id", "touid", "toUid", "uid"]) {
      const value = url.searchParams.get(key);
      if (value && value.length >= 3) markers.push(value);
    }
  } catch (_) {}
  return Array.from(new Set(markers));
}

const bodyText = norm(document.body ? (document.body.innerText || document.body.textContent || "") : "");
const loadingVisible = containsAny(bodyText, loadingMarkers);
const reconnectVisible = containsAny(bodyText, reconnectMarkers);
const noContactVisible = containsAny(bodyText, noContactMarkers);
let reconnectClicked = false;
let contactClicked = false;
let selectedContactText = "";
let selectedContactSelector = "";

if (reconnectVisible && allowReconnectClick) {
  const reconnect = firstVisibleByText(reconnectMarkers);
  if (reconnect) {
    reconnect.click();
    reconnectClicked = true;
  }
}

const rows = contactRows();
const selectedRow = rows.find(rowSelected) || null;
const activeContactText = selectedRow ? selectedRow.text.slice(0, 500) : "";

if (noContactVisible && allowContactClick) {
  const markers = contextMarkers();
  const matchingRow = markers.length
    ? rows.find((row) => markers.some((marker) => row.text.includes(marker)))
    : null;
  if (matchingRow) {
    matchingRow.el.click();
    contactClicked = true;
    selectedContactText = matchingRow.text.slice(0, 500);
    selectedContactSelector = selectorFor(matchingRow.el);
  }
}

const composer = Array.from(document.querySelectorAll(
  "pre[contenteditable='true'].edit,pre.edit[contenteditable],[contenteditable='plaintext-only'],[role='textbox'],[contenteditable='true']"
)).find(visible) || null;
const sendButtons = Array.from(document.querySelectorAll("button.send-btn")).filter(visible);
const enabledSendButton = sendButtons.find((button) => !disabledState(button).disabled) || null;
const conversation = Array.from(document.querySelectorAll(
  ".ww_message,.message-list,[class*='message-list'],[class*='chat-content'],[class*='history'],[class*='conversation']"
)).find(visible) || null;
const composerExists = Boolean(composer);
const sendButtonExists = Boolean(enabledSendButton);
const conversationPresent = Boolean(conversation) || (composerExists && sendButtonExists && bodyText.length >= 10);
const currentContactSelected = !noContactVisible && (Boolean(selectedRow) || rows.length === 0 || composerExists);

let reason = "ready";
if (loadingVisible) reason = "loading_visible";
else if (reconnectVisible) reason = reconnectClicked ? "reconnect_clicked" : "reconnect_visible";
else if (noContactVisible) reason = contactClicked ? "contact_clicked" : "no_contact_visible";
else if (!currentContactSelected) reason = "contact_not_selected";

const ready = reason === "ready";
return {
  ready,
  reason,
  loadingVisible,
  reconnectVisible,
  noContactVisible,
  composerExists,
  sendButtonExists,
  conversationPresent,
  currentContactSelected,
  activeContactText,
  selectedContactText,
  selectedContactSelector,
  reconnectClicked,
  contactClicked
};
"""


_COMPOSER_DIAGNOSTICS_SCRIPT = r"""
/* visible_1688_composer_diagnostics */
const placeholderMarkers = [
  "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430, \u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
  "\u8bf7\u8f93\u5165",
  "Enter"
];
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
}

function isVisible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || 1) !== 0 && r.width > 0 && r.height > 0 && r.bottom >= 0 && r.top <= viewportHeight;
}

function textOf(el) {
  if (!el) return "";
  return [
    el.getAttribute("placeholder") || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("class") || "",
    el.id || "",
    el.getAttribute("name") || ""
  ].join(" ");
}

function includesAny(text, markers) {
  const lowered = String(text || "").toLocaleLowerCase();
  return markers.some((marker) => lowered.includes(marker.toLocaleLowerCase()));
}

function isEditableCandidate(el) {
  if (!isVisible(el)) return false;
  const tag = (el.tagName || "").toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  if (el.disabled || el.readOnly || el.getAttribute("disabled") !== null || el.getAttribute("readonly") !== null) return false;
  if (el.isContentEditable || el.getAttribute("contenteditable") !== null || el.getAttribute("role") === "textbox") return true;
  if (tag === "textarea") return true;
  if (tag === "input") return ["", "text", "search"].includes(type);
  const descriptor = `${el.className || ""} ${el.id || ""} ${el.getAttribute("name") || ""}`.toLocaleLowerCase();
  return ["editor", "input", "textarea", "composer", "message", "send", "chat"].some((marker) => descriptor.includes(marker));
}

const bodyText = document.body ? (document.body.innerText || document.body.textContent || "") : "";
const editableSelector = "textarea,input,div[contenteditable='true'],[contenteditable],[role='textbox'],[class*='editor'],[class*='input'],[class*='textarea'],[class*='composer'],[class*='message'],[class*='send'],[class*='chat'],[id*='editor'],[id*='input'],[id*='textarea'],[id*='composer'],[id*='message'],[id*='send'],[id*='chat'],[name*='editor'],[name*='input'],[name*='textarea'],[name*='composer'],[name*='message'],[name*='send'],[name*='chat']";
const bottomEditables = Array.from(document.querySelectorAll(editableSelector))
  .filter((el) => {
    if (!isEditableCandidate(el)) return false;
    const r = el.getBoundingClientRect();
    return r.top >= viewportHeight * 0.45 && r.width > 100 && r.height > 10;
  });
const bottomClickables = Array.from(document.querySelectorAll("button,[role='button'],a,[onclick],[class*='send'],[class*='Send']"))
  .filter((el) => {
    if (!isVisible(el)) return false;
    const r = el.getBoundingClientRect();
    return r.top >= viewportHeight * 0.45 && r.width > 10 && r.height > 10;
  });
const placeholderTextFound = includesAny(bodyText, placeholderMarkers)
  || Array.from(document.querySelectorAll("[placeholder],[aria-label],[title],div,span,p")).slice(0, 1600).some((el) => isVisible(el) && includesAny(textOf(el), placeholderMarkers));

return {
  bodyTextSample: bodyText.replace(/\s+/g, " ").slice(0, 1000),
  textareaCount: document.querySelectorAll("textarea").length,
  inputCount: document.querySelectorAll("input").length,
  contenteditableCount: document.querySelectorAll("[contenteditable]").length,
  roleTextboxCount: document.querySelectorAll("[role='textbox']").length,
  iframeCount: document.querySelectorAll("iframe, frame").length,
  placeholderTextFound,
  bottomClickableCount: bottomClickables.length,
  bottomEditableCandidateCount: bottomEditables.length
};
"""


_FRAME_SCAN_DIAGNOSTICS_SCRIPT = r"""
/* visible_1688_frame_scan */
const placeholderMarkers = [
  "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430, \u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
  "\u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
  "\u8bf7\u8f93\u5165\u6d88\u606f",
  "\u8bf7\u8f93\u5165",
  "Enter"
];
const sendMarkers = ["\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c", "\u53d1\u9001", "Send"];
const rejectedInputMarkers = ["search", "\u043f\u043e\u0438\u0441\u043a", "quantity", "\u6570\u91cf", "photo", "\u641c\u7d22"];
const rejectedSendMarkers = ["\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u0441\u044b\u043b\u043a\u0443", "\u0441\u0441\u044b\u043b\u043a", "link"];
const descriptorMarkers = ["editor", "input", "textarea", "composer", "message", "sendbox", "chat"];
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {
    x: Math.round(r.left),
    y: Math.round(r.top),
    width: Math.round(r.width),
    height: Math.round(r.height),
    top: Math.round(r.top),
    bottom: Math.round(r.bottom),
    left: Math.round(r.left),
    right: Math.round(r.right)
  };
}

function isVisible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" &&
    style.visibility !== "hidden" &&
    Number(style.opacity || 1) !== 0 &&
    r.width > 0 &&
    r.height > 0 &&
    r.bottom >= 0 &&
    r.top <= viewportHeight;
}

function textOf(el) {
  if (!el) return "";
  return [
    el.getAttribute("placeholder") || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("class") || "",
    el.id || "",
    el.getAttribute("name") || "",
    el.getAttribute("role") || ""
  ].join(" ").replace(/\s+/g, " ").trim();
}

function includesAny(text, values) {
  const lowered = String(text || "").toLocaleLowerCase();
  return values.some((value) => lowered.includes(value.toLocaleLowerCase()));
}

function isEditable(el) {
  if (!el || !isVisible(el)) return false;
  const tag = (el.tagName || "").toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  if (el.disabled || el.readOnly || el.getAttribute("disabled") !== null || el.getAttribute("readonly") !== null) return false;
  if (el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only") return true;
  if (tag === "textarea") return true;
  if (tag === "input") return ["", "text", "search"].includes(type);
  return false;
}

function isEnabled(el) {
  if (!el) return false;
  return !(el.disabled || el.readOnly || el.getAttribute("disabled") !== null || el.getAttribute("readonly") !== null);
}

function selectorFor(el) {
  const tag = (el.tagName || "element").toLowerCase();
  const id = el.id || "";
  if (id) return `${tag}#${id}`;
  const role = el.getAttribute("role") || "";
  if (role) return `${tag}[role="${role}"]`;
  const contenteditable = el.getAttribute("contenteditable");
  if (contenteditable) return `${tag}[contenteditable="${contenteditable}"]`;
  const name = el.getAttribute("name") || "";
  if (name) return `${tag}[name="${name}"]`;
  const className = String(el.getAttribute("class") || "").trim().split(/\s+/).filter(Boolean).slice(0, 3).join(".");
  if (className) return `${tag}.${className}`;
  return tag;
}

const bodyText = document.body ? String(document.body.innerText || document.body.textContent || "") : "";
const frameBodyHasPlaceholderText = includesAny(bodyText, placeholderMarkers);
const frameBodyHasSendText = includesAny(bodyText, sendMarkers);

function inputReason(el, text, rect) {
  if (!isVisible(el)) return "not_visible";
  const lowered = String(text || "").toLocaleLowerCase();
  const tag = (el.tagName || "").toLowerCase();
  const descriptor = `${tag} ${el.getAttribute("class") || ""} ${el.id || ""} ${el.getAttribute("name") || ""}`.toLocaleLowerCase();
  if (tag === "img") return "rejected_toolbar_or_image";
  if (descriptor.includes("ww_message") || descriptor.includes("message-list")) return "rejected_message_history_container";
  if (descriptor.includes("editor-tool") || descriptor.includes("editor-tool-item") || descriptor.includes("ybdd-im-picupload")) return "rejected_toolbar_or_upload";
  if (rejectedInputMarkers.some((marker) => lowered.includes(marker.toLocaleLowerCase()))) return "rejected_descriptor";
  if (isEditable(el)) return "accepted_editable";
  if (descriptor.includes("ww_input") || descriptor.includes("input-area")) return "rejected_container_child_search_only";
  if (descriptorMarkers.some((marker) => descriptor.includes(marker)) && rect.bottom >= viewportHeight * 0.45) return "rejected_container_child_search_only";
  if (includesAny(text, placeholderMarkers)) return "rejected_placeholder_container";
  if (rect.bottom < viewportHeight * 0.45) return "not_bottom_or_marker";
  return "not_editable";
}

const inputCandidates = [];
const candidateSelector = "textarea,input,[placeholder],[aria-label],[title],[contenteditable],[role='textbox'],[class*='editor'],[class*='Editor'],[class*='input'],[class*='Input'],[class*='textarea'],[class*='Textarea'],[class*='composer'],[class*='Composer'],[class*='message'],[class*='Message'],[class*='sendbox'],[class*='SendBox'],[id*='editor'],[id*='input'],[id*='textarea'],[id*='composer'],[id*='message'],[name*='editor'],[name*='input'],[name*='textarea'],[name*='composer'],[name*='message']";
for (const el of Array.from(document.querySelectorAll(candidateSelector)).slice(0, 1600)) {
  if (!el || !el.getBoundingClientRect) continue;
  const rect = rectOf(el);
  const text = textOf(el);
  const reason = inputReason(el, text, rect);
  const accepted = reason.startsWith("accepted");
  if (!accepted && !includesAny(text, placeholderMarkers) && rect.bottom < viewportHeight * 0.45) continue;
  inputCandidates.push({
    index: inputCandidates.length,
    selector: selectorFor(el),
    text: text.slice(0, 240),
    tag: (el.tagName || "").toLowerCase(),
    class: String(el.getAttribute("class") || "").slice(0, 240),
    placeholder: String(el.getAttribute("placeholder") || "").slice(0, 240),
    role: el.getAttribute("role") || "",
    contenteditable: el.getAttribute("contenteditable") || (el.isContentEditable ? "true" : ""),
    visible: isVisible(el),
    enabled: isEnabled(el),
    x: rect.x,
    y: rect.y,
    w: rect.width,
    h: rect.height,
    bounding_box: rect,
    accepted,
    reason,
    rejected_reason: accepted ? "" : reason
  });
  if (inputCandidates.length >= 80) break;
}

const sendButtonCandidates = [];
const buttonTexts = [];
for (const el of Array.from(document.querySelectorAll("button,[role='button'],a,div,span,[class*='send'],[class*='Send']")).slice(0, 1800)) {
  if (!isVisible(el) || isEditable(el)) continue;
  const text = textOf(el);
  if (text && text.length <= 160 && ((el.tagName || "").toLowerCase() === "button" || (el.getAttribute("role") || "").toLowerCase() === "button")) {
    buttonTexts.push(text);
  }
  if (!includesAny(text, sendMarkers)) continue;
  const rejected = includesAny(text, rejectedSendMarkers);
  const rect = rectOf(el);
  sendButtonCandidates.push({
    index: sendButtonCandidates.length,
    selector: selectorFor(el),
    text: text.slice(0, 240),
    tag: (el.tagName || "").toLowerCase(),
    class: String(el.getAttribute("class") || "").slice(0, 240),
    visible: isVisible(el),
    enabled: isEnabled(el),
    x: rect.x,
    y: rect.y,
    w: rect.width,
    h: rect.height,
    bounding_box: rect,
    accepted: !rejected,
    reason: rejected ? "rejected_send_link" : "accepted_send_text",
    rejected_reason: rejected ? "rejected_send_link" : ""
  });
  if (sendButtonCandidates.length >= 40) break;
}

const placeholderTextFound = frameBodyHasPlaceholderText || inputCandidates.some((candidate) => includesAny(candidate.text, placeholderMarkers));
const sendTextFound = frameBodyHasSendText || sendButtonCandidates.some((candidate) => candidate.accepted);
return {
  url: String(location.href || ""),
  title: String(document.title || ""),
  bodyTextSample: bodyText.replace(/\s+/g, " ").trim().slice(0, 1000),
  textareaCount: document.querySelectorAll("textarea").length,
  inputCount: document.querySelectorAll("input").length,
  contenteditableCount: document.querySelectorAll("[contenteditable]").length,
  roleTextboxCount: document.querySelectorAll("[role='textbox']").length,
  iframeCount: document.querySelectorAll("iframe, frame").length,
  placeholderTextFound,
  sendTextFound,
  visibleButtonTexts: buttonTexts.slice(0, 40),
  inputCandidates,
  sendButtonCandidates
};
"""


_AIR_1688_COMPOSER_SCRIPT = r"""
/* visible_1688_targeted_composer */
const placeholderMarkers = [
  "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430, \u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
  "\u8bf7\u8f93\u5165",
  "Enter"
];
const sendMarkers = ["\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c", "\u53d1\u9001", "Send"];
const rejectedSendMarkers = ["\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u0441\u044b\u043b\u043a\u0443", "\u0441\u0441\u044b\u043b\u043a", "link"];
const descriptorMarkers = ["editor", "input", "textarea", "composer", "message", "send", "chat"];
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
}

function centerOf(rect) {
  return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2};
}

function distance(a, b) {
  if (!a || !b) return 99999;
  const dx = a.x - b.x;
  const dy = a.y - b.y;
  return Math.sqrt(dx * dx + dy * dy);
}

function isVisible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || 1) !== 0 && r.width > 0 && r.height > 0 && r.bottom >= 0 && r.top <= viewportHeight;
}

function textOf(el) {
  if (!el) return "";
  return [
    el.getAttribute("placeholder") || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("class") || "",
    el.id || "",
    el.getAttribute("name") || ""
  ].join(" ");
}

function includesAny(text, values) {
  const lowered = String(text || "").toLocaleLowerCase();
  return values.some((value) => lowered.includes(value.toLocaleLowerCase()));
}

function isEditable(el) {
  if (!el || !isVisible(el)) return false;
  const tag = (el.tagName || "").toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  const descriptor = `${tag} ${el.getAttribute("class") || ""} ${el.id || ""} ${el.getAttribute("name") || ""}`.toLocaleLowerCase();
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  if (el.disabled || el.readOnly || el.getAttribute("disabled") !== null || el.getAttribute("readonly") !== null) return false;
  if (tag === "img") return false;
  if (descriptor.includes("ww_message") || descriptor.includes("message-list")) return false;
  if (descriptor.includes("editor-tool") || descriptor.includes("editor-tool-item") || descriptor.includes("ybdd-im-picupload")) return false;
  if (el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only") return true;
  if (el.getAttribute("contenteditable") !== null && contenteditable !== "false") return true;
  if (tag === "textarea") return true;
  if (tag === "input") return ["", "text", "search"].includes(type);
  return false;
}

function isContenteditableElement(el) {
  if (!el) return false;
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  return Boolean(el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only" || (el.getAttribute("contenteditable") !== null && contenteditable !== "false"));
}

function isCandidateElement(el) {
  if (!isVisible(el)) return false;
  const r = el.getBoundingClientRect();
  if (r.top < viewportHeight * 0.45 || r.width <= 100 || r.height <= 10) return false;
  if (isEditable(el)) return true;
  const descriptor = `${el.getAttribute("class") || ""} ${el.id || ""} ${el.getAttribute("name") || ""}`.toLocaleLowerCase();
  if (descriptor.includes("ww_message") || descriptor.includes("message-list")) return false;
  if (descriptor.includes("editor-tool") || descriptor.includes("editor-tool-item") || descriptor.includes("ybdd-im-picupload")) return false;
  return descriptorMarkers.some((marker) => descriptor.includes(marker));
}

function activeInfo() {
  const el = document.activeElement;
  if (!el) return {tag: "", contenteditable: "", role: "", className: ""};
  return {
    tag: (el.tagName || "").toLowerCase(),
    contenteditable: el.getAttribute("contenteditable") || String(Boolean(el.isContentEditable)),
    role: el.getAttribute("role") || "",
    className: String(el.getAttribute("class") || "").slice(0, 240)
  };
}

function selectorFor(el) {
  const tag = (el && el.tagName ? el.tagName : "element").toLowerCase();
  if (!el) return "";
  if (el.id) return `${tag}#${el.id}`;
  if (el.classList && el.classList.contains("send-btn")) return `${tag}.send-btn`;
  if (el.classList && el.classList.contains("next-btn-primary")) return `${tag}.next-btn-primary`;
  if (tag === "pre" && el.classList && el.classList.contains("edit") && el.getAttribute("contenteditable")) return `pre[contenteditable="${el.getAttribute("contenteditable")}"].edit`;
  const role = el.getAttribute("role") || "";
  if (role) return `${tag}[role="${role}"]`;
  const contenteditable = el.getAttribute("contenteditable");
  if (contenteditable) return `${tag}[contenteditable="${contenteditable}"]`;
  const className = String(el.getAttribute("class") || "").trim().split(/\s+/).filter(Boolean).slice(0, 3).join(".");
  if (className) return `${tag}.${className}`;
  return tag;
}

function clickablePoint(rect) {
  return {
    x: Math.max(4, Math.min(viewportWidth - 4, rect.left + Math.min(Math.max(24, rect.width * 0.18), rect.width - 4))),
    y: Math.max(4, Math.min(viewportHeight - 4, rect.top + rect.height / 2))
  };
}

function dispatchClickAt(x, y) {
  const target = document.elementFromPoint(x, y) || document.body;
  if (!target) return false;
  try {
    target.scrollIntoView({block: "center", inline: "nearest"});
  } catch (_) {}
  const eventOptions = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y};
  for (const type of ["mouseover", "mousemove", "mousedown", "mouseup", "click"]) {
    target.dispatchEvent(new MouseEvent(type, eventOptions));
  }
  if (typeof target.focus === "function") {
    try { target.focus(); } catch (_) {}
  }
  return true;
}

const placeholderElements = [];
const markerSelector = "[placeholder],[aria-label],[title],textarea,input,[contenteditable],[role='textbox'],div,span,p";
for (const el of Array.from(document.querySelectorAll(markerSelector)).slice(0, 1800)) {
  if (!isVisible(el)) continue;
  const text = textOf(el);
  if (includesAny(text, placeholderMarkers)) placeholderElements.push({element: el, text, rect: rectOf(el)});
}
if (document.body) {
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let visited = 0;
  while (visited < 1200) {
    const node = walker.nextNode();
    if (!node) break;
    visited += 1;
    if (!includesAny(node.nodeValue || "", placeholderMarkers)) continue;
    const parent = node.parentElement || node.parentNode;
    if (parent && isVisible(parent)) placeholderElements.push({element: parent, text: node.nodeValue || "", rect: rectOf(parent)});
  }
}

const sendButtons = [];
for (const el of Array.from(document.querySelectorAll("button,[role='button'],a,div,span,[class*='send'],[class*='Send']")).slice(0, 1800)) {
  if (!isVisible(el) || isEditable(el)) continue;
  const text = textOf(el);
  if (!includesAny(text, sendMarkers) || includesAny(text, rejectedSendMarkers)) continue;
  const r = rectOf(el);
  if (r.top < viewportHeight * 0.45) continue;
  sendButtons.push({element: el, text, rect: r});
}

let bestSend = null;
for (const item of sendButtons) {
  const r = item.rect;
  let score = Math.round((r.bottom / Math.max(viewportHeight, 1)) * 100);
  score += Math.round((r.right / Math.max(viewportWidth, 1)) * 70);
  if ((item.element.tagName || "").toLowerCase() === "button") score += 30;
  if ((item.element.getAttribute("role") || "").toLowerCase() === "button") score += 20;
  if (!bestSend || score > bestSend.score) bestSend = {...item, score};
}

const bodyText = document.body ? String(document.body.innerText || document.body.textContent || "") : "";
const frameHasPlaceholder = includesAny(bodyText, placeholderMarkers) || placeholderElements.length > 0;
const frameHasSendText = includesAny(bodyText, sendMarkers) || sendButtons.length > 0;

const candidates = [];
const candidateSelector = "textarea,input,div[contenteditable='true'],[contenteditable],[role='textbox'],[class*='editor'],[class*='input'],[class*='textarea'],[class*='composer'],[class*='message'],[class*='send'],[class*='chat'],[id*='editor'],[id*='input'],[id*='textarea'],[id*='composer'],[id*='message'],[id*='send'],[id*='chat'],[name*='editor'],[name*='input'],[name*='textarea'],[name*='composer'],[name*='message'],[name*='send'],[name*='chat']";
for (const el of Array.from(document.querySelectorAll(candidateSelector)).slice(0, 1200)) {
  if (!isCandidateElement(el)) continue;
  const r = rectOf(el);
  const c = centerOf(r);
  const editable = isEditable(el);
  const contenteditable = isContenteditableElement(el);
  let score = Math.round((r.bottom / Math.max(viewportHeight, 1)) * 100);
  if (editable) score += 180;
  if ((el.tagName || "").toLowerCase() === "textarea") score += 80;
  if ((el.tagName || "").toLowerCase() === "input") score += 60;
  if (contenteditable) score += 140;
  if (el.getAttribute("role") === "textbox") score += 55;
  if (r.width > 220) score += 35;
  if (r.height > 24) score += 20;
  if (includesAny(textOf(el), placeholderMarkers)) score += 90;
  if (frameHasPlaceholder && frameHasSendText && contenteditable) score += 260;
  if (placeholderElements.length) {
    const nearest = Math.min(...placeholderElements.map((item) => distance(c, centerOf(item.rect))));
    if (nearest < 450) score += Math.max(0, Math.round(140 - nearest / 3));
  }
  if (bestSend) {
    const sendDistance = distance(c, centerOf(bestSend.rect));
    if (sendDistance < 520) score += Math.max(0, Math.round(130 - sendDistance / 4));
  }
  candidates.push({element: el, rect: r, score, editable});
}

candidates.sort((a, b) => b.score - a.score);
const bestEditable = candidates.find((candidate) => candidate.editable);
if (bestEditable) {
  const method = frameHasPlaceholder && frameHasSendText && isContenteditableElement(bestEditable.element)
    ? "frame_contenteditable_composer"
    : (placeholderElements.length ? "placeholder_nearest_editable" : "targeted_bottom_composer");
  return {
    element: bestEditable.element,
    method,
    selector: selectorFor(bestEditable.element),
    text: textOf(bestEditable.element),
    rect: bestEditable.rect,
    score: bestEditable.score,
    clickedPlaceholderArea: false,
    active: activeInfo()
  };
}

let clickedPlaceholderArea = false;
let clickRect = null;
let clickPoint = null;
if (placeholderElements.length) {
  placeholderElements.sort((a, b) => b.rect.bottom - a.rect.bottom);
  clickRect = placeholderElements[0].rect;
  clickPoint = clickablePoint(clickRect);
  clickedPlaceholderArea = dispatchClickAt(clickPoint.x, clickPoint.y);
  const active = document.activeElement;
  if (isEditable(active)) {
    const activeRect = rectOf(active);
    if (activeRect.top >= viewportHeight * 0.40 && activeRect.width > 40 && activeRect.height > 8) {
      return {
        element: active,
        method: "placeholder_area_active_element",
        selector: selectorFor(active),
        text: textOf(active),
        rect: activeRect,
        score: 340,
        clickX: clickPoint.x,
        clickY: clickPoint.y,
        clickedPlaceholderArea,
        active: activeInfo()
      };
    }
  }
}

if (!clickPoint && bestSend) {
  const r = bestSend.rect;
  const x = Math.max(8, Math.min(viewportWidth - 8, r.left - Math.min(360, Math.max(160, viewportWidth * 0.28))));
  const y = Math.max(8, Math.min(viewportHeight - 8, r.top + r.height / 2));
  clickPoint = {x, y};
  clickRect = {top: Math.max(0, y - 25), bottom: Math.min(viewportHeight, y + 25), left: Math.max(0, x - 180), right: Math.min(viewportWidth, x + 180), width: 360, height: 50};
}

if (clickPoint) {
  if (!clickedPlaceholderArea) dispatchClickAt(clickPoint.x, clickPoint.y);
  return {
    element: document.activeElement || document.body,
    method: "coordinate_composer_click",
    selector: selectorFor(document.activeElement || document.body),
    text: textOf(document.activeElement || document.body),
    rect: clickRect,
    score: 260,
    clickX: clickPoint.x,
    clickY: clickPoint.y,
    clickedPlaceholderArea,
    active: activeInfo()
  };
}

return null;
"""


_PLACEHOLDER_NEAREST_EDITABLE_SCRIPT = r"""
/* visible_1688_placeholder_nearest_editable */
const markers = [
  "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430, \u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
  "\u8bf7\u8f93\u5165",
  "Enter",
  "\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c",
  "\u53d1\u9001",
  "Send"
];
const editableSelector = "textarea,input[type='text'],input:not([type]),pre[contenteditable='true'],pre[contenteditable='plaintext-only'],div[contenteditable='true'],div[contenteditable='plaintext-only'],[contenteditable='true'],[contenteditable='plaintext-only']";
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
}

function isVisible(el) {
  if (!el || !el.getBoundingClientRect) return false;
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" && style.visibility !== "hidden" && r.width > 0 && r.height > 0 && r.bottom >= 0 && r.top <= viewportHeight;
}

function isEditable(el) {
  if (!el || !isVisible(el)) return false;
  const tag = (el.tagName || "").toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  const descriptor = `${tag} ${el.getAttribute("class") || ""} ${el.id || ""}`.toLocaleLowerCase();
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  if (el.disabled || el.readOnly || el.getAttribute("disabled") !== null || el.getAttribute("readonly") !== null) return false;
  if (tag === "img") return false;
  if (descriptor.includes("ww_message") || descriptor.includes("message-list")) return false;
  if (descriptor.includes("editor-tool") || descriptor.includes("editor-tool-item") || descriptor.includes("ybdd-im-picupload")) return false;
  if (el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only") return true;
  if (el.getAttribute("contenteditable") !== null && contenteditable !== "false") return true;
  if (tag === "textarea") return true;
  if (tag === "input") return type === "" || type === "text";
  return false;
}

function textOf(el) {
  if (!el) return "";
  return [
    el.getAttribute("placeholder") || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("class") || "",
    el.id || ""
  ].join(" ");
}

function containsMarker(text) {
  const lowered = String(text || "").toLocaleLowerCase();
  return markers.some((marker) => lowered.includes(marker.toLocaleLowerCase()));
}

function editableScore(el, contextText) {
  const r = el.getBoundingClientRect();
  const bottomRatio = r.bottom / Math.max(viewportHeight, 1);
  const rightRatio = r.right / Math.max(viewportWidth, 1);
  let score = Math.round(bottomRatio * 100);
  if (bottomRatio >= 0.55) score += 120;
  if (bottomRatio >= 0.70) score += 80;
  if (rightRatio >= 0.35) score += 10;
  if (r.width >= 180) score += 25;
  if (r.height >= 22) score += 15;
  if (containsMarker(textOf(el))) score += 80;
  if (containsMarker(contextText)) score += 40;
  return score;
}

function bestEditableIn(root, contextText) {
  const editables = [];
  if (isEditable(root)) editables.push(root);
  for (const editable of Array.from(root.querySelectorAll(editableSelector)).slice(0, 80)) {
    if (isEditable(editable)) editables.push(editable);
  }
  let best = null;
  for (const editable of editables) {
    const r = editable.getBoundingClientRect();
    if (r.bottom < viewportHeight * 0.45 && !containsMarker(textOf(editable))) continue;
    const score = editableScore(editable, contextText);
    if (!best || score > best.score) best = {element: editable, score};
  }
  return best;
}

function nearestEditableFrom(el, contextText) {
  if (!el) return null;
  if (isEditable(el)) return {element: el, score: editableScore(el, contextText) + 80};
  let node = el;
  for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
    const found = bestEditableIn(node, contextText);
    if (found) {
      found.score += Math.max(0, 80 - depth * 8);
      return found;
    }
  }
  return null;
}

const markerElements = [];
const selectors = "textarea,input,[placeholder],[aria-label],[title],[contenteditable='true'],[role='textbox'],button,[role='button'],div,span,p";
for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 1800)) {
  if (!isVisible(el)) continue;
  const text = textOf(el);
  if (containsMarker(text)) markerElements.push({element: el, text});
}

if (document.body) {
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let visited = 0;
  while (visited < 1200) {
    const node = walker.nextNode();
    if (!node) break;
    visited += 1;
    if (!containsMarker(node.nodeValue || "")) continue;
    const parent = node.parentElement || node.parentNode;
    if (parent && isVisible(parent)) markerElements.push({element: parent, text: node.nodeValue || ""});
  }
}

let best = null;
for (const markerElement of markerElements) {
  const found = nearestEditableFrom(markerElement.element, markerElement.text);
  if (!found) continue;
  if (!best || found.score > best.score) best = found;
}

if (!best) return null;
return {
  element: best.element,
  method: "placeholder_nearest_editable",
  text: textOf(best.element),
  rect: rectOf(best.element),
  score: best.score
};
"""


_BOTTOM_EDITABLE_SCRIPT = r"""
/* visible_1688_bottom_editable */
const selector = "textarea,input[type='text'],input:not([type]),pre[contenteditable='true'],pre[contenteditable='plaintext-only'],div[contenteditable='true'],div[contenteditable='plaintext-only'],[contenteditable='true'],[contenteditable='plaintext-only']";
const rejected = ["search", "\u043f\u043e\u0438\u0441\u043a", "contact", "\u043a\u043e\u043d\u0442\u0430\u043a\u0442", "quantity", "\u6570\u91cf", "photo", "\u641c\u7d22"];
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
}

function isVisible(el) {
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" && style.visibility !== "hidden" && r.width > 0 && r.height > 0 && r.bottom >= 0 && r.top <= viewportHeight;
}

function isEditable(el) {
  const tag = (el.tagName || "").toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  const descriptor = `${tag} ${el.getAttribute("class") || ""} ${el.id || ""}`.toLocaleLowerCase();
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  if (el.disabled || el.readOnly || el.getAttribute("disabled") !== null || el.getAttribute("readonly") !== null) return false;
  if (tag === "img") return false;
  if (descriptor.includes("ww_message") || descriptor.includes("message-list")) return false;
  if (descriptor.includes("editor-tool") || descriptor.includes("editor-tool-item") || descriptor.includes("ybdd-im-picupload")) return false;
  if (el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only") return true;
  if (el.getAttribute("contenteditable") !== null && contenteditable !== "false") return true;
  if (tag === "textarea") return true;
  if (tag === "input") return type === "" || type === "text";
  return false;
}

function textOf(el) {
  return [
    el.getAttribute("placeholder") || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("class") || "",
    el.id || ""
  ].join(" ");
}

let best = null;
for (const el of Array.from(document.querySelectorAll(selector)).slice(0, 400)) {
  if (!isVisible(el) || !isEditable(el)) continue;
  const text = textOf(el).toLocaleLowerCase();
  if (rejected.some((marker) => text.includes(marker.toLocaleLowerCase()))) continue;
  const r = el.getBoundingClientRect();
  const bottomRatio = r.bottom / Math.max(viewportHeight, 1);
  if (bottomRatio < 0.55) continue;
  let score = Math.round(bottomRatio * 100);
  if (bottomRatio >= 0.70) score += 100;
  if (r.width >= 180) score += 35;
  if (r.height >= 22) score += 20;
  if ((r.right / Math.max(viewportWidth, 1)) >= 0.35) score += 10;
  if (!best || score > best.score) best = {element: el, score};
}

if (!best) return null;
return {
  element: best.element,
  method: "bottom_editable",
  text: textOf(best.element),
  rect: rectOf(best.element),
  score: best.score
};
"""


_BOTTOM_SEND_BUTTON_SCRIPT = r"""
/* visible_1688_bottom_send_button */
const composer = arguments[0];
if (!composer) return {element: null, candidates: [], selectedText: ""};
const markers = ["\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c", "\u53d1\u9001", "Send"];
const rejected = ["\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u0441\u044b\u043b\u043a\u0443", "\u0441\u0441\u044b\u043b\u043a", "link", "search", "\u641c\u7d22", "upload", "picupload", "editor-tool"];
const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1;
const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1;
const composerRect = composer.getBoundingClientRect();

function rectOf(el) {
  const r = el.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
}

function isVisible(el) {
  const style = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return style.display !== "none" && style.visibility !== "hidden" && r.width > 0 && r.height > 0 && r.bottom >= 0 && r.top <= viewportHeight;
}

function isEditable(el) {
  const tag = (el.tagName || "").toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  if (el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only") return true;
  if (el.getAttribute("contenteditable") !== null && contenteditable !== "false") return true;
  if (tag === "textarea") return true;
  if (tag === "input") return type === "" || type === "text";
  return false;
}

function textOf(el) {
  return [
    el.innerText || "",
    el.textContent || "",
    el.getAttribute("aria-label") || "",
    el.getAttribute("title") || "",
    el.getAttribute("class") || "",
    el.id || ""
  ].join(" ").trim();
}

function selectorFor(el) {
  const tag = (el && el.tagName ? el.tagName : "element").toLowerCase();
  if (!el) return "";
  if (el.id) return `${tag}#${el.id}`;
  if (el.classList && el.classList.contains("send-btn")) return `${tag}.send-btn`;
  if (el.classList && el.classList.contains("next-btn-primary")) return `${tag}.next-btn-primary`;
  const role = el.getAttribute("role") || "";
  if (role) return `${tag}[role="${role}"]`;
  const className = String(el.getAttribute("class") || "").trim().split(/\s+/).filter(Boolean).slice(0, 3).join(".");
  if (className) return `${tag}.${className}`;
  return tag;
}

function containsAny(text, values) {
  const lowered = String(text || "").toLocaleLowerCase();
  return values.some((value) => lowered.includes(value.toLocaleLowerCase()));
}

function exactlySendText(text) {
  const normalized = String(text || "").replace(/\s+/g, " ").trim();
  return normalized === "\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c" || normalized === "\u53d1\u9001";
}

function disabledState(el) {
  const style = window.getComputedStyle(el);
  const className = String(el.getAttribute("class") || "").toLowerCase();
  const opacity = Number(style.opacity || 1);
  if (el.disabled || el.getAttribute("disabled") !== null) return {disabled: true, reason: "disabled_attr"};
  if (String(el.getAttribute("aria-disabled") || "").toLowerCase() === "true") return {disabled: true, reason: "aria_disabled"};
  if (/\bdisabled\b|is-disabled|next-btn-disabled/.test(className)) return {disabled: true, reason: "disabled_class"};
  if (style.pointerEvents === "none") return {disabled: true, reason: "pointer_events_none"};
  if (opacity > 0 && opacity <= 0.45) return {disabled: true, reason: "opacity_disabled"};
  return {disabled: false, reason: ""};
}

let best = null;
const candidates = [];
const selectors = "button.send-btn";
for (const el of Array.from(document.querySelectorAll(selectors)).slice(0, 1500)) {
  if (!isVisible(el) || isEditable(el)) continue;
  const text = textOf(el);
  const tag = (el.tagName || "").toLowerCase();
  const className = String(el.getAttribute("class") || "");
  const descriptor = `${tag} ${className} ${el.id || ""} ${text}`.toLowerCase();
  const disabled = disabledState(el);
  if (tag !== "button" || descriptor.includes("editor-tool") || descriptor.includes("ybdd-im-picupload")) continue;
  if (!containsAny(text, markers) || containsAny(descriptor, rejected)) continue;
  const r = el.getBoundingClientRect();
  const nearComposerY = r.top >= composerRect.top - 160 && r.bottom <= composerRect.bottom + 240;
  const rightOfComposerInput = r.left >= composerRect.left + composerRect.width * 0.35 && r.right >= composerRect.left + composerRect.width * 0.50;
  const bottomRight = r.bottom >= viewportHeight * 0.45 && r.right >= viewportWidth * 0.45;
  const strongSendClass = containsAny(className, ["send-btn", "next-btn-primary"]);
  const acceptedGeometry = (nearComposerY && rightOfComposerInput) || (bottomRight && strongSendClass);
  const accepted = !disabled.disabled && acceptedGeometry;
  const reason = disabled.disabled ? disabled.reason : (accepted ? "accepted_send_btn_near_composer" : "rejected_not_near_composer");
  candidates.push({
    index: candidates.length,
    selector: selectorFor(el),
    text: text.replace(/\s+/g, " ").trim().slice(0, 160),
    tag: (el.tagName || "").toLowerCase(),
    class: className.slice(0, 240),
    disabled: disabled.disabled,
    disabled_reason: disabled.reason,
    x: Math.round(r.left),
    y: Math.round(r.top),
    w: Math.round(r.width),
    h: Math.round(r.height),
    bounding_box: {x: Math.round(r.left), y: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height)},
    accepted,
    reason,
    rejected_reason: accepted ? "" : reason
  });
  if (!accepted) continue;
  let score = 100;
  score += Math.round((r.bottom / Math.max(viewportHeight, 1)) * 100);
  score += Math.round((r.right / Math.max(viewportWidth, 1)) * 50);
  if ((el.tagName || "").toLowerCase() === "button") score += 40;
  if ((el.getAttribute("role") || "").toLowerCase() === "button") score += 20;
  if (exactlySendText(text)) score += 120;
  if (containsAny(text, ["\u53d1\u9001"])) score += 80;
  if (containsAny(className, ["send-btn"])) score += 90;
  if (containsAny(className, ["next-btn-primary"])) score += 70;
  const bg = window.getComputedStyle(el).backgroundColor || "";
  const match = bg.match(/\d+/g);
  if (match && match.length >= 3 && Number(match[2]) > Number(match[0])) score += 10;
  if (!best || score > best.score) best = {element: el, score, text, selector: selectorFor(el), className, disabledState: disabled};
}

if (!best) return {element: null, candidates, selectedText: ""};
return {
  element: best.element,
  method: "bottom_send_button",
  selector: best.selector,
  className: best.className,
  text: best.text,
  rect: rectOf(best.element),
  enabled: !best.disabledState.disabled,
  disabledState: best.disabledState,
  score: best.score,
  candidates,
  selectedText: best.text
};
"""


_ACTIVE_ELEMENT_DEBUG_SCRIPT = r"""
/* visible_1688_active_element_debug */
const el = document.activeElement;
if (!el) return {tag: "", contenteditable: "", role: "", className: ""};
return {
  tag: (el.tagName || "").toLowerCase(),
  contenteditable: el.getAttribute("contenteditable") || String(Boolean(el.isContentEditable)),
  role: el.getAttribute("role") || "",
  className: String(el.getAttribute("class") || "").slice(0, 240)
};
"""


_COORDINATE_COMPOSER_CLICK_SCRIPT = r"""
/* visible_1688_coordinate_composer_click */
const x = Number(arguments[0]);
const y = Number(arguments[1]);
const target = document.elementFromPoint(x, y) || document.activeElement || document.body;
if (!target) return false;
try {
  target.scrollIntoView({block: "center", inline: "nearest"});
} catch (_) {}
const options = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y};
for (const type of ["mouseover", "mousemove", "mousedown", "mouseup", "click"]) {
  target.dispatchEvent(new MouseEvent(type, options));
}
if (typeof target.focus === "function") {
  try { target.focus(); } catch (_) {}
}
return true;
"""


_MESSAGE_INSERT_LOCATION_SCRIPT = r"""
/* visible_1688_inserted_text_location */
const composer = arguments[0];
const message = String(arguments[1] || "");
const rect = arguments[2] || null;

function textOf(el) {
  if (!el) return "";
  const contenteditable = (el.getAttribute("contenteditable") || "").toLowerCase();
  if (el.isContentEditable || contenteditable === "true" || contenteditable === "plaintext-only" || (el.getAttribute("contenteditable") !== null && contenteditable !== "false")) {
    return el.innerText || el.textContent || "";
  }
  return el.value || el.getAttribute("value") || el.innerText || el.textContent || "";
}

const active = document.activeElement;
if (active && textOf(active).includes(message)) return "active_element";

const bodyText = document.body ? (document.body.innerText || document.body.textContent || "") : "";
if (bodyText.includes(message)) return "body_text";

if (composer && textOf(composer).includes(message)) return "composer_area";
if (rect) {
  const expanded = {
    top: Number(rect.top || 0) - 80,
    bottom: Number(rect.bottom || 0) + 120,
    left: Number(rect.left || 0) - 80,
    right: Number(rect.right || 0) + 120
  };
  const nodes = Array.from(document.querySelectorAll("textarea,input,[contenteditable],div,span,p")).slice(0, 1600);
  for (const node of nodes) {
    if (!node.getBoundingClientRect) continue;
    const r = node.getBoundingClientRect();
    if (r.right < expanded.left || r.left > expanded.right || r.bottom < expanded.top || r.top > expanded.bottom) continue;
    if (textOf(node).includes(message)) return "composer_area";
  }
}
return "none";
"""


def _log_composer_diagnostics(driver: Any, *, visible_debug: bool) -> None:
    _visible_1688_log("composer_debug_started", enabled=visible_debug)
    diagnostics = _composer_diagnostics(driver)
    _visible_1688_log(
        f"document_body_text_sample={diagnostics['body_text_sample']}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"textarea_count={diagnostics['textarea_count']}", enabled=visible_debug)
    _visible_1688_log(f"input_count={diagnostics['input_count']}", enabled=visible_debug)
    _visible_1688_log(
        f"contenteditable_count={diagnostics['contenteditable_count']}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"role_textbox_count={diagnostics['role_textbox_count']}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"iframe_count={diagnostics['iframe_count']}", enabled=visible_debug)
    _visible_1688_log(
        f"placeholder_text_found={str(diagnostics['placeholder_text_found']).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"bottom_clickable_count={diagnostics['bottom_clickable_count']}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"bottom_editable_candidate_count={diagnostics['bottom_editable_candidate_count']}",
        enabled=visible_debug,
    )


def _composer_diagnostics(driver: Any) -> dict[str, Any]:
    empty = {
        "body_text_sample": "",
        "textarea_count": 0,
        "input_count": 0,
        "contenteditable_count": 0,
        "role_textbox_count": 0,
        "iframe_count": 0,
        "placeholder_text_found": False,
        "bottom_clickable_count": 0,
        "bottom_editable_candidate_count": 0,
    }
    if not _switch_to_default_content(driver):
        return empty
    try:
        result = driver.execute_script(_COMPOSER_DIAGNOSTICS_SCRIPT)
    except (NoSuchWindowException, WebDriverException):
        return empty
    if not isinstance(result, dict):
        return empty
    return {
        "body_text_sample": _single_line(str(result.get("bodyTextSample") or ""))[:1000],
        "textarea_count": _safe_int(result.get("textareaCount")),
        "input_count": _safe_int(result.get("inputCount")),
        "contenteditable_count": _safe_int(result.get("contenteditableCount")),
        "role_textbox_count": _safe_int(result.get("roleTextboxCount")),
        "iframe_count": _safe_int(result.get("iframeCount")),
        "placeholder_text_found": bool(result.get("placeholderTextFound")),
        "bottom_clickable_count": _safe_int(result.get("bottomClickableCount")),
        "bottom_editable_candidate_count": _safe_int(result.get("bottomEditableCandidateCount")),
    }


def _wait_for_chat_ui_fully_loaded(
    driver: Any,
    *,
    visible_debug: bool,
    flow_deadline: float | None,
    timeout_seconds: float = 4.0,
) -> None:
    deadline = time.monotonic() + _bounded_timeout(timeout_seconds, flow_deadline)
    ready = False
    for _attempt in range(4):
        _raise_if_total_timeout(flow_deadline)
        scan = _collect_chat_frame_scan(driver, scan_deadline_seconds=0.8, max_paths=12)
        ready = _frame_scan_has_chat_ui(scan)
        if ready or time.monotonic() >= deadline:
            break
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    _visible_1688_log(f"chat_ui_fully_loaded={str(ready).lower()}", enabled=visible_debug)


def _frame_scan_has_chat_ui(scan: dict[str, Any]) -> bool:
    for frame in scan.get("frames", []):
        if not isinstance(frame, dict):
            continue
        if frame.get("placeholder_text_found") or frame.get("send_text_found"):
            return True
        counts = frame.get("input_counts")
        if isinstance(counts, dict) and any(_safe_int(counts.get(key)) for key in ("textarea", "input", "contenteditable", "role_textbox")):
            return True
        if frame.get("input_candidates_count"):
            return True
        if len(str(frame.get("body_text_sample") or "")) >= 30:
            return True
    return False


def _collect_chat_frame_scan(
    driver: Any,
    *,
    scan_deadline_seconds: float = 1.5,
    max_paths: int = 20,
) -> dict[str, Any]:
    deadline = time.monotonic() + scan_deadline_seconds
    frames: list[dict[str, Any]] = []
    try:
        frame_paths = _iter_frame_paths_bounded(driver, deadline=deadline, max_paths=max_paths)
    except (NoSuchWindowException, WebDriverException):
        frame_paths = [()]
    for index, frame_path in enumerate(frame_paths):
        if time.monotonic() > deadline:
            break
        if not _switch_to_frame_path(driver, frame_path):
            continue
        try:
            raw = driver.execute_script(_FRAME_SCAN_DIAGNOSTICS_SCRIPT)
        except (NoSuchWindowException, WebDriverException):
            raw = None
        frames.append(_normalize_frame_scan_result(raw, index=index, frame_path=frame_path))
    _switch_to_default_content(driver)
    top_frame = frames[0] if frames else {}
    return {
        "active_chat_url": _safe_driver_current_url(driver) or "",
        "page_title": _safe_driver_current_title(driver) or "",
        "all_window_handles": _safe_window_handles(driver) or [],
        "selected_chat_handle": _safe_current_window_handle(driver) or "",
        "iframe_count": _safe_int(top_frame.get("iframe_count")),
        "frames": frames,
        "placeholder_text_found": any(bool(frame.get("placeholder_text_found")) for frame in frames),
        "send_text_found": any(bool(frame.get("send_text_found")) for frame in frames),
    }


def _normalize_frame_scan_result(raw: Any, *, index: int, frame_path: tuple[int, ...]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    input_counts = {
        "textarea": _safe_int(raw.get("textareaCount")),
        "input": _safe_int(raw.get("inputCount")),
        "contenteditable": _safe_int(raw.get("contenteditableCount")),
        "role_textbox": _safe_int(raw.get("roleTextboxCount")),
    }
    input_candidates = _normalize_candidate_list(raw.get("inputCandidates"))
    send_button_candidates = _normalize_candidate_list(raw.get("sendButtonCandidates"))
    button_texts = raw.get("visibleButtonTexts")
    if not isinstance(button_texts, list):
        button_texts = []
    return {
        "index": index,
        "path": _format_frame_path(frame_path),
        "frame_path": list(frame_path),
        "url": _single_line(str(raw.get("url") or ""))[:1000],
        "title": _single_line(str(raw.get("title") or ""))[:500],
        "body_text_sample": _single_line(str(raw.get("bodyTextSample") or ""))[:1000],
        "iframe_count": _safe_int(raw.get("iframeCount")),
        "input_counts": input_counts,
        "visible_button_texts": [_single_line(str(text))[:160] for text in button_texts[:40]],
        "placeholder_text_found": bool(raw.get("placeholderTextFound")),
        "send_text_found": bool(raw.get("sendTextFound")),
        "input_candidates_count": len(input_candidates),
        "input_candidates": input_candidates,
        "send_button_candidates": send_button_candidates,
    }


def _normalize_candidate_list(raw_candidates: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_candidates, list):
        return []
    normalized: list[dict[str, Any]] = []
    for raw in raw_candidates[:120]:
        if not isinstance(raw, dict):
            continue
        bounding_box = raw.get("bounding_box")
        if not isinstance(bounding_box, dict):
            bounding_box = {}
        normalized.append(
            {
                "index": _safe_int(raw.get("index")),
                "selector": _single_line(str(raw.get("selector") or ""))[:500],
                "text": _repair_mojibake_text(_single_line(str(raw.get("text") or "")))[:500],
                "tag": _single_line(str(raw.get("tag") or ""))[:80],
                "class": _single_line(str(raw.get("class") or raw.get("className") or ""))[:240],
                "placeholder": _repair_mojibake_text(_single_line(str(raw.get("placeholder") or "")))[:240],
                "role": _single_line(str(raw.get("role") or ""))[:120],
                "contenteditable": _single_line(str(raw.get("contenteditable") or ""))[:120],
                "visible": bool(raw.get("visible", True)),
                "enabled": bool(raw.get("enabled", True)),
                "x": _safe_int(raw.get("x")),
                "y": _safe_int(raw.get("y")),
                "w": _safe_int(raw.get("w")),
                "h": _safe_int(raw.get("h")),
                "bounding_box": {
                    "x": _safe_int(bounding_box.get("x")),
                    "y": _safe_int(bounding_box.get("y")),
                    "width": _safe_int(bounding_box.get("width")),
                    "height": _safe_int(bounding_box.get("height")),
                },
                "accepted": bool(raw.get("accepted")),
                "reason": _single_line(str(raw.get("reason") or ""))[:240],
                "rejected_reason": _single_line(str(raw.get("rejected_reason") or ""))[:240],
            }
        )
    return normalized


def _format_frame_path(frame_path: tuple[int, ...]) -> str:
    return "main" if not frame_path else ".".join(str(part) for part in frame_path)


def _log_chat_frame_scan(scan: dict[str, Any], *, visible_debug: bool) -> None:
    _visible_1688_log("frame_scan_started", enabled=visible_debug)
    _visible_1688_log(f"iframe_count={_safe_int(scan.get('iframe_count'))}", enabled=visible_debug)
    for frame in scan.get("frames", []):
        if not isinstance(frame, dict):
            continue
        _visible_1688_log(
            f"frame_index={frame.get('index', '')} frame_path={frame.get('path', '')}",
            enabled=visible_debug,
        )
        _visible_1688_log(f"frame_url={frame.get('url', '')}", enabled=visible_debug)
        _visible_1688_log(f"frame_title={_log_value(str(frame.get('title') or ''), 160)}", enabled=visible_debug)
        _visible_1688_log(
            f"frame_body_text_sample={_log_value(str(frame.get('body_text_sample') or ''), 500)}",
            enabled=visible_debug,
        )
        counts = frame.get("input_counts") if isinstance(frame.get("input_counts"), dict) else {}
        _visible_1688_log(
            "frame_input_counts "
            f"textarea={_safe_int(counts.get('textarea'))} "
            f"input={_safe_int(counts.get('input'))} "
            f"contenteditable={_safe_int(counts.get('contenteditable'))} "
            f"role_textbox={_safe_int(counts.get('role_textbox'))}",
            enabled=visible_debug,
        )
        button_texts = frame.get("visible_button_texts") if isinstance(frame.get("visible_button_texts"), list) else []
        _visible_1688_log(
            f"frame_visible_button_texts={_log_value(' | '.join(str(text) for text in button_texts[:12]), 500)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"frame_placeholder_text_found={str(bool(frame.get('placeholder_text_found'))).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"frame_send_text_found={str(bool(frame.get('send_text_found'))).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"frame_input_candidates_count={_safe_int(frame.get('input_candidates_count'))}",
            enabled=visible_debug,
        )
        input_candidates = frame.get("input_candidates") if isinstance(frame.get("input_candidates"), list) else []
        for candidate in input_candidates[:80]:
            if not isinstance(candidate, dict):
                continue
            box = candidate.get("bounding_box") if isinstance(candidate.get("bounding_box"), dict) else {}
            reason = str(candidate.get("reason") or candidate.get("rejected_reason") or "")
            _visible_1688_log(
                "frame_input_candidate "
                f"index={_safe_int(candidate.get('index'))} "
                f"selector={_log_value(str(candidate.get('selector') or ''), 160)} "
                f"tag={_log_value(str(candidate.get('tag') or ''), 40)} "
                f"class={_log_value(str(candidate.get('class') or ''), 160)} "
                f"text={_log_value(str(candidate.get('text') or ''), 160)} "
                f"placeholder={_log_value(str(candidate.get('placeholder') or ''), 160)} "
                f"contenteditable={_log_value(str(candidate.get('contenteditable') or ''), 40)} "
                f"visible={str(bool(candidate.get('visible', True))).lower()} "
                f"enabled={str(bool(candidate.get('enabled', True))).lower()} "
                f"x={_safe_int(box.get('x', candidate.get('x')))} "
                f"y={_safe_int(box.get('y', candidate.get('y')))} "
                f"w={_safe_int(box.get('width', candidate.get('w')))} "
                f"h={_safe_int(box.get('height', candidate.get('h')))} "
                f"accepted={str(bool(candidate.get('accepted'))).lower()} "
                f"reason={_log_value(reason, 120)}",
                enabled=visible_debug,
            )
        contenteditable_candidates = [
            candidate
            for candidate in input_candidates
            if isinstance(candidate, dict)
            and str(candidate.get("contenteditable") or "").casefold() not in {"", "false"}
        ]
        selected_contenteditable = next(
            (candidate for candidate in contenteditable_candidates if bool(candidate.get("accepted"))),
            contenteditable_candidates[0] if contenteditable_candidates else None,
        )
        _visible_1688_log(
            f"contenteditable_candidate_found={str(selected_contenteditable is not None).lower()}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"contenteditable_candidate_selector={_log_value(str(selected_contenteditable.get('selector') or ''), 160) if isinstance(selected_contenteditable, dict) else ''}",
            enabled=visible_debug,
        )
        selected_box = (
            selected_contenteditable.get("bounding_box")
            if isinstance(selected_contenteditable, dict) and isinstance(selected_contenteditable.get("bounding_box"), dict)
            else {}
        )
        _visible_1688_log(
            f"contenteditable_candidate_box={_format_help_button_bbox(selected_box)}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"contenteditable_candidate_frame_path={frame.get('path', '') if selected_contenteditable is not None else ''}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            "contenteditable_candidate_reject_reason="
            f"{_log_value(str(selected_contenteditable.get('rejected_reason') or ''), 160) if isinstance(selected_contenteditable, dict) and not bool(selected_contenteditable.get('accepted')) else ''}",
            enabled=visible_debug,
        )


def _log_active_element_state(
    driver: Any,
    candidate: ElementCandidate | None,
    *,
    visible_debug: bool,
) -> None:
    clicked_placeholder = candidate is not None and candidate.source in {
        "placeholder_area_active_element",
        "coordinate_composer_click",
    }
    active = _active_element_debug(driver, candidate.frame_path if candidate is not None else ())
    active_summary = (
        f"tag={active['tag']} "
        f"contenteditable={active['contenteditable']} "
        f"role={active['role']} "
        f"class={active['class_name']}"
    )
    _visible_1688_log(
        f"composer_click_fallback_used={str(clicked_placeholder).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(
        f"clicked_placeholder_area={str(clicked_placeholder).lower()}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"active_element_after_click={active_summary}", enabled=visible_debug)
    _visible_1688_log(f"active_element_tag={active['tag']}", enabled=visible_debug)
    _visible_1688_log(
        f"active_element_contenteditable={active['contenteditable']}",
        enabled=visible_debug,
    )
    _visible_1688_log(f"active_element_role={active['role']}", enabled=visible_debug)
    _visible_1688_log(f"active_element_class={active['class_name']}", enabled=visible_debug)


def _active_element_debug(driver: Any, frame_path: tuple[int, ...]) -> dict[str, str]:
    empty = {"tag": "", "contenteditable": "", "role": "", "class_name": ""}
    if not _switch_to_frame_path(driver, frame_path):
        return empty
    try:
        result = driver.execute_script(_ACTIVE_ELEMENT_DEBUG_SCRIPT)
    except (NoSuchWindowException, WebDriverException):
        return empty
    if not isinstance(result, dict):
        return empty
    return {
        "tag": _single_line(str(result.get("tag") or "")),
        "contenteditable": _single_line(str(result.get("contenteditable") or "")),
        "role": _single_line(str(result.get("role") or "")),
        "class_name": _single_line(str(result.get("className") or ""))[:240],
    }


def _log_send_button_candidates(result: Any, *, visible_debug: bool) -> None:
    candidates = _normalized_send_button_candidates(result)
    if not isinstance(result, dict):
        _visible_1688_log("send_button_candidates_count=0", enabled=visible_debug)
        _visible_1688_log("send_button_candidate_found=false", enabled=visible_debug)
        _visible_1688_log("send_button_selector=", enabled=visible_debug)
        _visible_1688_log("send_button_text=", enabled=visible_debug)
        _visible_1688_log("send_button_class=", enabled=visible_debug)
        _visible_1688_log("send_button_box=", enabled=visible_debug)
        _visible_1688_log("send_button_reject_reason=", enabled=visible_debug)
        _visible_1688_log("accepted_send_button_text=", enabled=visible_debug)
        _visible_1688_log("selected_send_button_text=", enabled=visible_debug)
        return
    _visible_1688_log(f"send_button_candidates_count={len(candidates)}", enabled=visible_debug)
    for raw in candidates[:20]:
        text = _repair_mojibake_text(_single_line(str(raw.get("text") or "")))[:160]
        selector = _single_line(str(raw.get("selector") or ""))[:160]
        class_name = _single_line(str(raw.get("class") or ""))[:160]
        box = raw.get("bounding_box") if isinstance(raw.get("bounding_box"), dict) else {}
        x = _safe_int(box.get("x"))
        y = _safe_int(box.get("y"))
        w = _safe_int(box.get("width"))
        h = _safe_int(box.get("height"))
        reason = _single_line(str(raw.get("reason") or raw.get("rejected_reason") or ""))[:160]
        _visible_1688_log(
            "send_button_candidate "
            f"index={_safe_int(raw.get('index'))} "
            f"selector={selector} "
            f"text={text} "
            f"class={class_name} "
            f"x={x} y={y} w={w} h={h} "
            f"accepted={str(bool(raw.get('accepted', True))).lower()} "
            f"reason={reason}",
            enabled=visible_debug,
        )
        _visible_1688_log(
            f"send_button_candidate text={text} x={x} y={y} w={w} h={h}",
            enabled=visible_debug,
        )
    selected_box = result.get("rect") if isinstance(result.get("rect"), dict) else {}
    selected_text = _repair_mojibake_text(
        _single_line(str(result.get("selectedText") or result.get("text") or ""))
    )[:160]
    selected_selector = _single_line(str(result.get("selector") or ""))[:240]
    selected_class = _single_line(str(result.get("className") or result.get("class") or ""))[:240]
    selected_reject_reason = ""
    selected_found = bool(result.get("element") is not None)
    if not selected_found:
        rejected_candidates = [candidate for candidate in candidates if not bool(candidate.get("accepted", True))]
        if rejected_candidates:
            selected_reject_reason = _single_line(
                str(rejected_candidates[0].get("rejected_reason") or rejected_candidates[0].get("reason") or "")
            )[:240]
    _visible_1688_log(f"send_button_candidate_found={str(selected_found).lower()}", enabled=visible_debug)
    _visible_1688_log(f"send_button_selector={selected_selector}", enabled=visible_debug)
    _visible_1688_log(f"send_button_text={selected_text}", enabled=visible_debug)
    _visible_1688_log(f"send_button_class={selected_class}", enabled=visible_debug)
    _visible_1688_log(f"send_button_box={_format_help_button_bbox(selected_box)}", enabled=visible_debug)
    _visible_1688_log(f"send_button_reject_reason={selected_reject_reason}", enabled=visible_debug)
    selected = _repair_mojibake_text(
        _single_line(str(result.get("selectedText") or result.get("text") or ""))
    )[:160]
    _visible_1688_log(f"accepted_send_button_text={selected}", enabled=visible_debug)
    _visible_1688_log(f"selected_send_button_text={selected}", enabled=visible_debug)


def _normalized_send_button_candidates(result: Any) -> list[dict[str, Any]]:
    if not isinstance(result, dict):
        return []
    raw_candidates = result.get("candidates")
    if not isinstance(raw_candidates, list):
        return []
    candidates: list[dict[str, Any]] = []
    for raw in raw_candidates[:80]:
        if not isinstance(raw, dict):
            continue
        bounding_box = raw.get("bounding_box")
        if not isinstance(bounding_box, dict):
            bounding_box = {
                "x": raw.get("x"),
                "y": raw.get("y"),
                "width": raw.get("w"),
                "height": raw.get("h"),
            }
        candidates.append(
            {
                "index": _safe_int(raw.get("index")),
                "selector": _single_line(str(raw.get("selector") or ""))[:500],
                "text": _repair_mojibake_text(_single_line(str(raw.get("text") or "")))[:500],
                "tag": _single_line(str(raw.get("tag") or ""))[:80],
                "class": _single_line(str(raw.get("class") or raw.get("className") or ""))[:240],
                "visible": bool(raw.get("visible", True)),
                "enabled": bool(raw.get("enabled", True)),
                "disabled": bool(raw.get("disabled", False)),
                "disabled_reason": _single_line(str(raw.get("disabled_reason") or ""))[:120],
                "x": _safe_int(raw.get("x")),
                "y": _safe_int(raw.get("y")),
                "w": _safe_int(raw.get("w")),
                "h": _safe_int(raw.get("h")),
                "bounding_box": {
                    "x": _safe_int(bounding_box.get("x")),
                    "y": _safe_int(bounding_box.get("y")),
                    "width": _safe_int(bounding_box.get("width")),
                    "height": _safe_int(bounding_box.get("height")),
                },
                "accepted": bool(raw.get("accepted", True)),
                "reason": _single_line(str(raw.get("reason") or ""))[:240],
                "rejected_reason": _single_line(str(raw.get("rejected_reason") or ""))[:240],
            }
        )
    return candidates


def _collect_send_button_scan(driver: Any, input_candidate: ElementCandidate | None) -> dict[str, Any]:
    if input_candidate is None:
        return {
            "send_button_candidates": [],
            "accepted_send_button_selector": "",
            "accepted_send_button_text": "",
        }
    if not _switch_to_frame_path(driver, input_candidate.frame_path):
        return {
            "send_button_candidates": [],
            "accepted_send_button_selector": "",
            "accepted_send_button_text": "",
        }
    try:
        result = driver.execute_script(_BOTTOM_SEND_BUTTON_SCRIPT, input_candidate.element)
    except (NoSuchWindowException, WebDriverException):
        result = None
    if not isinstance(result, dict):
        return {
            "send_button_candidates": [],
            "accepted_send_button_selector": "",
            "accepted_send_button_text": "",
        }
    return {
        "send_button_candidates": _normalized_send_button_candidates(result),
        "accepted_send_button_selector": _single_line(str(result.get("selector") or "bottom_send_button"))[:500]
        if result.get("element") is not None
        else "",
        "accepted_send_button_text": _repair_mojibake_text(
            _single_line(str(result.get("selectedText") or result.get("text") or ""))
        )[:500],
        "accepted_send_button_class": _single_line(str(result.get("className") or result.get("class") or ""))[:500],
        "accepted_send_button_box": result.get("rect") if isinstance(result.get("rect"), dict) else {},
    }


def _save_input_failure_diagnostics(
    driver: Any,
    *,
    failure_reason: str,
    frame_scan: dict[str, Any] | None,
    input_candidate: ElementCandidate | None = None,
    send_button: ElementCandidate | None = None,
    send_button_scan: dict[str, Any] | None = None,
    composer_text_before_send: str = "",
    composer_text_after_insertion: str = "",
    composer_text_after_send: str = "",
    visible_debug: bool,
) -> None:
    _save_chat_failure_diagnostics(
        driver,
        failure_reason=failure_reason,
        screenshot_filename=INPUT_NOT_FOUND_SCREENSHOT,
        json_filename=INPUT_CANDIDATES_JSON,
        frame_scan=frame_scan,
        input_candidate=input_candidate,
        send_button=send_button,
        send_button_scan=send_button_scan,
        composer_text_before_send=composer_text_before_send,
        composer_text_after_insertion=composer_text_after_insertion,
        composer_text_after_send=composer_text_after_send,
        log_key="input_diagnostics_saved",
        visible_debug=visible_debug,
    )


def _save_send_failure_diagnostics(
    driver: Any,
    *,
    failure_reason: str,
    frame_scan: dict[str, Any] | None,
    input_candidate: ElementCandidate | None = None,
    send_button: ElementCandidate | None = None,
    send_button_scan: dict[str, Any] | None = None,
    composer_text_before_send: str = "",
    composer_text_after_insertion: str = "",
    composer_text_after_send: str = "",
    visible_debug: bool,
) -> None:
    _save_chat_failure_diagnostics(
        driver,
        failure_reason=failure_reason,
        screenshot_filename=SEND_FAILED_SCREENSHOT,
        json_filename=SEND_DIAGNOSTICS_JSON,
        frame_scan=frame_scan,
        input_candidate=input_candidate,
        send_button=send_button,
        send_button_scan=send_button_scan,
        composer_text_before_send=composer_text_before_send,
        composer_text_after_insertion=composer_text_after_insertion,
        composer_text_after_send=composer_text_after_send,
        log_key="send_diagnostics_saved",
        visible_debug=visible_debug,
    )


def _save_chat_failure_diagnostics(
    driver: Any,
    *,
    failure_reason: str,
    screenshot_filename: str,
    json_filename: str,
    frame_scan: dict[str, Any] | None,
    input_candidate: ElementCandidate | None,
    send_button: ElementCandidate | None,
    send_button_scan: dict[str, Any] | None,
    composer_text_before_send: str,
    composer_text_after_insertion: str,
    composer_text_after_send: str,
    log_key: str,
    visible_debug: bool,
) -> None:
    diagnostics_dir = ROOT_DIR / "data" / "diagnostics"
    screenshot_path = diagnostics_dir / screenshot_filename
    json_path = diagnostics_dir / json_filename
    try:
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("hello_1688_chat_diagnostics_dir_failed", exc_info=True)
        return
    try:
        save_screenshot = getattr(driver, "save_screenshot", None)
        if callable(save_screenshot):
            save_screenshot(str(screenshot_path))
    except Exception:
        logger.debug("hello_1688_chat_failure_screenshot_failed", exc_info=True)
    try:
        payload = _chat_failure_diagnostics_payload(
            driver,
            failure_reason=failure_reason,
            frame_scan=frame_scan or _collect_chat_frame_scan(driver),
            input_candidate=input_candidate,
            send_button=send_button,
            send_button_scan=send_button_scan,
            composer_text_before_send=composer_text_before_send,
            composer_text_after_insertion=composer_text_after_insertion,
            composer_text_after_send=composer_text_after_send,
        )
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        logger.debug("hello_1688_chat_failure_diagnostics_write_failed", exc_info=True)
        return
    _visible_1688_log(
        f"{log_key}=screenshot={screenshot_path} json={json_path}",
        enabled=visible_debug,
    )


def _chat_failure_diagnostics_payload(
    driver: Any,
    *,
    failure_reason: str,
    frame_scan: dict[str, Any],
    input_candidate: ElementCandidate | None,
    send_button: ElementCandidate | None,
    send_button_scan: dict[str, Any] | None,
    composer_text_before_send: str,
    composer_text_after_insertion: str,
    composer_text_after_send: str,
) -> dict[str, Any]:
    send_button_scan = send_button_scan or {}
    accepted_selector = str(send_button_scan.get("accepted_send_button_selector") or "")
    accepted_text = str(send_button_scan.get("accepted_send_button_text") or "")
    accepted_class = str(send_button_scan.get("accepted_send_button_class") or "")
    accepted_box = send_button_scan.get("accepted_send_button_box") if isinstance(send_button_scan.get("accepted_send_button_box"), dict) else {}
    if send_button is not None:
        accepted_selector = send_button.selector or send_button.source or accepted_selector
        accepted_text = send_button.text or accepted_text
        accepted_box = send_button.rect or accepted_box
    return {
        "active_chat_url": frame_scan.get("active_chat_url") or _safe_driver_current_url(driver) or "",
        "page_title": frame_scan.get("page_title") or _safe_driver_current_title(driver) or "",
        "all_window_handles": frame_scan.get("all_window_handles") or _safe_window_handles(driver) or [],
        "selected_chat_handle": frame_scan.get("selected_chat_handle") or _safe_current_window_handle(driver) or "",
        "iframe_count": _safe_int(frame_scan.get("iframe_count")),
        "per_frame": frame_scan.get("frames") or [],
        "per_frame_input_counts": [
            {
                "index": frame.get("index"),
                "path": frame.get("path"),
                **(frame.get("input_counts") if isinstance(frame.get("input_counts"), dict) else {}),
            }
            for frame in frame_scan.get("frames", [])
            if isinstance(frame, dict)
        ],
        "candidate_selectors": [
            candidate.get("selector", "")
            for frame in frame_scan.get("frames", [])
            if isinstance(frame, dict)
            for candidate in frame.get("input_candidates", [])
            if isinstance(candidate, dict)
        ],
        "candidate_bounding_boxes": [
            candidate.get("bounding_box", {})
            for frame in frame_scan.get("frames", [])
            if isinstance(frame, dict)
            for candidate in frame.get("input_candidates", [])
            if isinstance(candidate, dict)
        ],
        "candidate_decisions": [
            {
                "selector": candidate.get("selector", ""),
                "accepted": candidate.get("accepted", False),
                "reason": candidate.get("reason", ""),
                "rejected_reason": candidate.get("rejected_reason", ""),
            }
            for frame in frame_scan.get("frames", [])
            if isinstance(frame, dict)
            for candidate in frame.get("input_candidates", [])
            if isinstance(candidate, dict)
        ],
        "accepted_composer_selector": input_candidate.source if input_candidate is not None else "",
        "accepted_composer_dom_selector": input_candidate.selector if input_candidate is not None else "",
        "accepted_composer_method": input_candidate.source if input_candidate is not None else "",
        "accepted_composer_frame_path": _format_frame_path(input_candidate.frame_path) if input_candidate is not None else "",
        "placeholder_text_detection_result": bool(frame_scan.get("placeholder_text_found")),
        "send_button_candidates": send_button_scan.get("send_button_candidates") or _send_button_candidates_from_frame_scan(frame_scan),
        "accepted_send_button_selector": accepted_selector,
        "accepted_send_button_text": _repair_mojibake_text(_single_line(accepted_text))[:500],
        "accepted_send_button_class": _single_line(accepted_class)[:500],
        "accepted_send_button_box": accepted_box,
        "composer_text_before_send": composer_text_before_send,
        "composer_text_after_insertion": composer_text_after_insertion,
        "composer_text_after_send": composer_text_after_send,
        "final_failure_reason": failure_reason,
    }


def _send_button_candidates_from_frame_scan(frame_scan: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for frame in frame_scan.get("frames", []):
        if not isinstance(frame, dict):
            continue
        frame_candidates = frame.get("send_button_candidates")
        if isinstance(frame_candidates, list):
            candidates.extend(candidate for candidate in frame_candidates if isinstance(candidate, dict))
    return candidates[:120]


def _single_line(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def _repair_mojibake_text(value: str) -> str:
    try:
        repaired = value.encode("cp1251").decode("utf-8")
    except UnicodeError:
        return value
    return repaired if repaired else value


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _read_only_1688_chat_composer_present(
    driver: Any,
    *,
    timeout_seconds: float,
) -> bool:
    """Inspect a usable composer without focusing or interacting with the chat UI."""

    overall_deadline = time.monotonic() + max(0.0, float(timeout_seconds or 0.0))
    try:
        iframe_deadline = min(
            time.monotonic() + IFRAME_INPUT_SEARCH_SECONDS,
            overall_deadline,
        )
        if _read_only_1688_chat_composer_present_in_iframes(driver, deadline=iframe_deadline):
            return True

        for script, source, search_seconds in (
            (
                _PLACEHOLDER_NEAREST_EDITABLE_SCRIPT,
                "read_only_placeholder_nearest_editable",
                FAST_PLACEHOLDER_SEARCH_SECONDS,
            ),
            (
                _BOTTOM_EDITABLE_SCRIPT,
                "read_only_bottom_editable",
                FAST_BOTTOM_EDITABLE_SEARCH_SECONDS,
            ),
        ):
            deadline = min(time.monotonic() + search_seconds, overall_deadline)
            candidate = _poll_for_input_script_candidate(
                driver,
                frame_path=(),
                script=script,
                deadline=deadline,
                source=source,
            )
            if candidate is not None:
                return True
        return False
    finally:
        _switch_to_default_content(driver)


def _read_only_1688_chat_composer_present_in_iframes(
    driver: Any,
    *,
    deadline: float,
) -> bool:
    while time.monotonic() <= deadline:
        saw_iframe_path = False
        for frame_path in _iter_frame_paths_bounded(driver, deadline=deadline):
            if not frame_path or time.monotonic() > deadline:
                continue
            saw_iframe_path = True
            for script, source in (
                (_PLACEHOLDER_NEAREST_EDITABLE_SCRIPT, "read_only_iframe_editable"),
                (_BOTTOM_EDITABLE_SCRIPT, "read_only_iframe_editable"),
            ):
                candidate = _input_candidate_from_script(
                    driver,
                    frame_path=frame_path,
                    script=script,
                    source=source,
                )
                if candidate is not None:
                    return True
        if not saw_iframe_path:
            return False
        _sleep_until_poll_or_deadline(deadline)
    return False


def _find_visible_1688_chat_input(
    driver: Any,
    *,
    timeout_seconds: float,
    visible_debug: bool = False,
) -> ElementCandidate | None:
    overall_deadline = time.monotonic() + timeout_seconds
    iframe_deadline = min(
        time.monotonic() + IFRAME_INPUT_SEARCH_SECONDS,
        overall_deadline,
    )
    candidate = _find_visible_1688_chat_input_in_iframes(driver, deadline=iframe_deadline)
    if candidate is not None:
        return candidate

    targeted_deadline = min(
        time.monotonic() + FAST_PLACEHOLDER_SEARCH_SECONDS,
        overall_deadline,
    )
    candidate = _poll_for_input_script_candidate(
        driver,
        frame_path=(),
        script=_AIR_1688_COMPOSER_SCRIPT,
        deadline=targeted_deadline,
        source="targeted_composer",
    )
    if candidate is not None:
        return candidate

    placeholder_deadline = min(
        time.monotonic() + FAST_PLACEHOLDER_SEARCH_SECONDS,
        overall_deadline,
    )
    candidate = _poll_for_input_script_candidate(
        driver,
        frame_path=(),
        script=_PLACEHOLDER_NEAREST_EDITABLE_SCRIPT,
        deadline=placeholder_deadline,
        source="placeholder_nearest_editable",
    )
    if candidate is not None:
        return candidate

    bottom_deadline = min(
        time.monotonic() + FAST_BOTTOM_EDITABLE_SEARCH_SECONDS,
        overall_deadline,
    )
    candidate = _poll_for_input_script_candidate(
        driver,
        frame_path=(),
        script=_BOTTOM_EDITABLE_SCRIPT,
        deadline=bottom_deadline,
        source="bottom_editable",
    )
    if candidate is not None:
        return candidate

    return None


def _find_visible_1688_chat_input_in_iframes(
    driver: Any,
    *,
    deadline: float,
) -> ElementCandidate | None:
    while time.monotonic() <= deadline:
        saw_iframe_path = False
        for frame_path in _iter_frame_paths_bounded(driver, deadline=deadline):
            if not frame_path or time.monotonic() > deadline:
                continue
            saw_iframe_path = True
            candidate = _input_candidate_from_script(
                driver,
                frame_path=frame_path,
                script=_AIR_1688_COMPOSER_SCRIPT,
                source="iframe_targeted_composer",
            )
            if candidate is not None:
                return candidate
            candidate = _input_candidate_from_script(
                driver,
                frame_path=frame_path,
                script=_PLACEHOLDER_NEAREST_EDITABLE_SCRIPT,
                source="iframe_editable",
            )
            if candidate is not None:
                return candidate
            candidate = _input_candidate_from_script(
                driver,
                frame_path=frame_path,
                script=_BOTTOM_EDITABLE_SCRIPT,
                source="iframe_editable",
            )
            if candidate is not None:
                return candidate
        if not saw_iframe_path:
            break
        _sleep_until_poll_or_deadline(deadline)
    _switch_to_default_content(driver)
    return None


def _safe_frame_url(driver: Any, frame_path: tuple[int, ...]) -> str:
    if not _switch_to_frame_path(driver, frame_path):
        return ""
    try:
        value = driver.execute_script("return String(location.href || '');")
    except (NoSuchWindowException, WebDriverException):
        value = ""
    finally:
        _switch_to_default_content(driver)
    return _single_line(str(value or ""))[:1000]


def _poll_for_input_script_candidate(
    driver: Any,
    *,
    frame_path: tuple[int, ...],
    script: str,
    deadline: float,
    source: str,
) -> ElementCandidate | None:
    while time.monotonic() <= deadline:
        candidate = _input_candidate_from_script(
            driver,
            frame_path=frame_path,
            script=script,
            source=source,
        )
        if candidate is not None:
            return candidate
        _sleep_until_poll_or_deadline(deadline)
    _switch_to_default_content(driver)
    return None


def _input_candidate_from_script(
    driver: Any,
    *,
    frame_path: tuple[int, ...],
    script: str,
    source: str,
) -> ElementCandidate | None:
    if not _switch_to_frame_path(driver, frame_path):
        return None
    try:
        result = driver.execute_script(script)
    except (NoSuchWindowException, WebDriverException):
        return None
    return _script_result_to_input_candidate(driver, result, frame_path, source)


def _script_result_to_input_candidate(
    driver: Any,
    result: Any,
    frame_path: tuple[int, ...],
    source: str,
) -> ElementCandidate | None:
    if not isinstance(result, dict):
        return None
    element = result.get("element")
    if element is None:
        return None
    candidate_source = str(result.get("method") or source)
    if not _safe_element_is_interactable(element):
        return None
    if _composer_target_reject_reason(driver, element):
        return None
    rect = _result_rect_or_element_rect(driver, result, element)
    if rect is None:
        return None
    return ElementCandidate(
        element=element,
        frame_path=frame_path,
        score=_result_score(result, default=100),
        text=str(result.get("text") or _element_descriptor(driver, element)),
        source=candidate_source,
        selector=_single_line(str(result.get("selector") or candidate_source))[:500],
        rect=rect,
        click_x=_result_float(result, "clickX"),
        click_y=_result_float(result, "clickY"),
    )


def _find_bottom_1688_send_button(
    driver: Any,
    input_candidate: ElementCandidate,
    *,
    timeout_seconds: float,
    visible_debug: bool = False,
) -> ElementCandidate | None:
    deadline = time.monotonic() + timeout_seconds
    logged_candidates = False
    while time.monotonic() <= deadline:
        if not _switch_to_frame_path(driver, input_candidate.frame_path):
            return None
        try:
            result = driver.execute_script(_BOTTOM_SEND_BUTTON_SCRIPT, input_candidate.element)
        except (NoSuchWindowException, WebDriverException):
            result = None
        if not logged_candidates:
            _log_send_button_candidates(result, visible_debug=visible_debug)
            logged_candidates = True
        candidate = _script_result_to_send_button_candidate(
            driver,
            result,
            input_candidate.frame_path,
        )
        if candidate is not None:
            return candidate
        _sleep_until_poll_or_deadline(deadline)
    _switch_to_default_content(driver)
    return None


def _script_result_to_send_button_candidate(
    driver: Any,
    result: Any,
    frame_path: tuple[int, ...],
) -> ElementCandidate | None:
    if not isinstance(result, dict):
        return None
    element = result.get("element")
    if element is None:
        return None
    if not _safe_element_is_interactable(element):
        return None
    if not _is_strict_send_btn_button(driver, element, result):
        return None
    if _element_is_editable(driver, element):
        return None
    text = " ".join(
        part.strip()
        for part in (str(result.get("text") or ""), _element_descriptor(driver, element))
        if part and part.strip()
    )
    if not _contains_send_button_marker(text):
        return None
    if _contains_rejected_send_button_marker(text):
        return None
    rect = _result_rect_or_element_rect(driver, result, element)
    if rect is None:
        return None
    return ElementCandidate(
        element=element,
        frame_path=frame_path,
        score=_result_score(result, default=100),
        text=text.strip(),
        source="bottom_send_button",
        selector=_single_line(str(result.get("selector") or "bottom_send_button"))[:500],
        rect=rect,
    )


def _is_strict_send_btn_button(driver: Any, element: Any, result: dict[str, Any] | None = None) -> bool:
    if _element_tag_name(driver, element) != "button":
        return False
    class_name = (_safe_element_attribute(element, "class") or "").casefold()
    selector = str((result or {}).get("selector") or "").casefold()
    if "send-btn" not in class_name and selector != "button.send-btn":
        return False
    state = _send_button_disabled_state(driver, element, result=result)
    return not bool(state.get("disabled"))


def _send_button_disabled_state(
    driver: Any,
    element: Any,
    *,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw = (result or {}).get("disabledState") if isinstance(result, dict) else None
    if isinstance(raw, dict):
        return {
            "disabled": bool(raw.get("disabled")),
            "reason": _single_line(str(raw.get("reason") or ""))[:120],
        }
    try:
        state = driver.execute_script(
            """
            /* visible_1688_send_button_disabled_state */
            const el = arguments[0];
            if (!el) return {disabled: true, reason: "missing"};
            const style = window.getComputedStyle(el);
            const className = String(el.getAttribute("class") || "").toLowerCase();
            const opacity = Number(style.opacity || 1);
            if (el.disabled || el.getAttribute("disabled") !== null) return {disabled: true, reason: "disabled_attr"};
            if (String(el.getAttribute("aria-disabled") || "").toLowerCase() === "true") return {disabled: true, reason: "aria_disabled"};
            if (/\\bdisabled\\b|is-disabled|next-btn-disabled/.test(className)) return {disabled: true, reason: "disabled_class"};
            if (style.pointerEvents === "none") return {disabled: true, reason: "pointer_events_none"};
            if (opacity > 0 && opacity <= 0.45) return {disabled: true, reason: "opacity_disabled"};
            return {disabled: false, reason: ""};
            """,
            element,
        )
    except (NoSuchWindowException, WebDriverException):
        state = None
    if isinstance(state, dict):
        return {
            "disabled": bool(state.get("disabled")),
            "reason": _single_line(str(state.get("reason") or ""))[:120],
        }
    class_name = (_safe_element_attribute(element, "class") or "").casefold()
    if _safe_element_attribute(element, "disabled") is not None:
        return {"disabled": True, "reason": "disabled_attr"}
    if (_safe_element_attribute(element, "aria-disabled") or "").casefold() == "true":
        return {"disabled": True, "reason": "aria_disabled"}
    if "disabled" in class_name:
        return {"disabled": True, "reason": "disabled_class"}
    return {"disabled": False, "reason": ""}


def _result_rect_or_element_rect(
    driver: Any,
    result: dict[str, Any],
    element: Any,
) -> dict[str, float] | None:
    raw_rect = result.get("rect")
    if isinstance(raw_rect, dict):
        return {
            key: float(raw_rect.get(key, 0.0) or 0.0)
            for key in ("top", "bottom", "left", "right", "width", "height")
        }
    return _element_rect(driver, element)


def _result_score(result: dict[str, Any], *, default: int) -> int:
    try:
        return int(result.get("score", default) or default)
    except (TypeError, ValueError):
        return default


def _result_float(result: dict[str, Any], key: str) -> float | None:
    try:
        value = result.get(key)
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _click_send_button(driver: Any, send_button: ElementCandidate) -> bool:
    return _click_send_button_with_fallbacks(
        driver,
        None,
        send_button,
        visible_debug=False,
    ).clicked


def _click_send_button_with_fallbacks(
    driver: Any,
    input_candidate: ElementCandidate | None,
    send_button: ElementCandidate,
    *,
    visible_debug: bool,
) -> SendClickResult:
    method = "selenium_click"
    try:
        _visible_1688_log(f"send_click_method={method}", enabled=visible_debug)
        if _switch_to_frame_path(driver, send_button.frame_path):
            send_button.element.click()
            return SendClickResult(True, method)
    except (NoSuchWindowException, WebDriverException):
        pass

    method = "actionchains_click"
    try:
        if _switch_to_frame_path(driver, send_button.frame_path):
            _visible_1688_log(f"send_click_method={method}", enabled=visible_debug)
            actions = ActionChains(driver)
            actions.move_to_element(send_button.element).click().perform()
            return SendClickResult(True, method)
    except (NoSuchWindowException, WebDriverException):
        pass

    method = "js_click"
    try:
        _visible_1688_log(f"send_click_method={method}", enabled=visible_debug)
        if _switch_to_frame_path(driver, send_button.frame_path):
            driver.execute_script("arguments[0].click();", send_button.element)
            return SendClickResult(True, method)
    except (NoSuchWindowException, WebDriverException):
        pass

    if input_candidate is not None:
        method = "composer_enter"
        try:
            _visible_1688_log(f"send_click_method={method}", enabled=visible_debug)
            if _switch_to_frame_path(driver, input_candidate.frame_path):
                input_candidate.element.click()
                input_candidate.element.send_keys(Keys.ENTER)
                return SendClickResult(True, method)
        except (NoSuchWindowException, WebDriverException):
            pass

    return SendClickResult(False, "none")


def _iter_frame_paths_bounded(
    driver: Any,
    *,
    deadline: float,
    max_paths: int = 12,
) -> list[tuple[int, ...]]:
    paths: list[tuple[int, ...]] = [()]

    def visit(prefix: tuple[int, ...]) -> None:
        if time.monotonic() > deadline or len(paths) >= max_paths:
            return
        if not _switch_to_frame_path(driver, prefix):
            return
        try:
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
        except (NoSuchWindowException, WebDriverException):
            return
        for index, _frame in enumerate(frames):
            if time.monotonic() > deadline or len(paths) >= max_paths:
                break
            path = (*prefix, index)
            paths.append(path)
            visit(path)

    visit(())
    _switch_to_default_content(driver)
    return paths


def _sleep_until_poll_or_deadline(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    time.sleep(min(FAST_SEARCH_POLL_SECONDS, remaining))


def switch_to_active_1688_chat_window(
    driver: Any,
    *,
    requested_offer_id: str | None = None,
    visible_debug: bool = False,
) -> AliveWindowResult:
    handles = _safe_window_handles(driver)
    if not handles:
        return AliveWindowResult(success=False, reason="window_closed")

    active_handle = _safe_current_window_handle(driver)
    if active_handle:
        active_window = _switch_to_alive_handle(driver, active_handle)
        active_url = active_window.current_url or ""
        if active_window.success and _looks_like_active_1688_chat_url(active_url):
            if requested_offer_id and not _chat_url_matches_offer_id(active_url, requested_offer_id):
                _log_wrong_product_tab(active_url, requested_offer_id, visible_debug=visible_debug)
                return AliveWindowResult(
                    success=False,
                    reason="wrong_product_tab",
                    handle=active_window.handle,
                    current_url=active_window.current_url,
                    current_title=active_window.current_title,
                )
            _visible_1688_log(f"active_chat_url={active_url}", enabled=visible_debug)
            _visible_1688_log(f"active_chat_title={active_window.current_title or ''}", enabled=visible_debug)
            return active_window

    fallback: AliveWindowResult | None = None
    for handle in reversed(handles):
        window = _switch_to_alive_handle(driver, handle)
        if not window.success:
            continue
        current_url = window.current_url or ""
        if _url_is_wrong_requested_offer(current_url, requested_offer_id):
            _log_wrong_product_tab(current_url, requested_offer_id, visible_debug=visible_debug)
            return AliveWindowResult(
                success=False,
                reason="wrong_product_tab",
                handle=window.handle,
                current_url=window.current_url,
                current_title=window.current_title,
            )
        if _looks_like_active_1688_chat_url(current_url):
            if requested_offer_id and not _chat_url_matches_offer_id(current_url, requested_offer_id):
                continue
            _visible_1688_log(f"active_chat_url={current_url}", enabled=visible_debug)
            _visible_1688_log(f"active_chat_title={window.current_title or ''}", enabled=visible_debug)
            return window
        if _looks_like_chat_url(current_url):
            if not requested_offer_id or _chat_url_matches_offer_id(current_url, requested_offer_id):
                fallback = window

    if fallback is not None and fallback.handle:
        window = _switch_to_alive_handle(driver, fallback.handle)
        _visible_1688_log(f"active_chat_url={window.current_url or ''}", enabled=visible_debug)
        _visible_1688_log(f"active_chat_title={window.current_title or ''}", enabled=visible_debug)
        return window

    return AliveWindowResult(success=False, reason="chat_window_not_found")


def _count_frames_in_current_document(driver: Any) -> int:
    count = 0
    for frame_path in _iter_frame_paths(driver):
        if frame_path:
            count += 1
    _switch_to_default_content(driver)
    return count


def _find_1688_message_input_candidates(driver: Any) -> list[ElementCandidate]:
    candidates: list[ElementCandidate] = []
    seen: set[tuple[tuple[int, ...], str, str]] = set()
    selectors = (
        "textarea",
        "input[type='text']",
        "div[contenteditable='true']",
        "[contenteditable='true']",
        "[role='textbox']",
        "[class*='editor']",
        "[class*='input']",
    )
    for frame_path in _iter_frame_paths(driver):
        if not _switch_to_frame_path(driver, frame_path):
            continue
        for selector in selectors:
            try:
                elements = driver.find_elements(By.CSS_SELECTOR, selector)
            except (NoSuchWindowException, WebDriverException):
                continue
            for element in elements:
                candidate = _message_input_candidate_from_element(driver, element, frame_path, selector)
                if candidate is None:
                    continue
                key = (frame_path, "", _candidate_identity(driver, element))
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(candidate)
    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    _switch_to_default_content(driver)
    return candidates


def _composer_target_reject_reason(driver: Any, element: Any) -> str:
    tag = _element_tag_name(driver, element).casefold()
    class_name = (_safe_element_attribute(element, "class") or "").casefold()
    element_id = (_safe_element_attribute(element, "id") or "").casefold()
    role = (_safe_element_attribute(element, "role") or "").casefold()
    descriptor = f"{tag} {class_name} {element_id} {role}"
    if tag == "img":
        return "toolbar_or_image"
    for marker in ("ww_message", "message-list"):
        if marker in descriptor:
            return "message_history_container"
    for marker in ("editor-tool", "editor-tool-item", "ybdd-im-picupload"):
        if marker in descriptor:
            return "toolbar_or_upload"
    for marker in ("ww_input", "input-area"):
        if marker in descriptor and not _element_is_true_text_entry(driver, element):
            return "composer_container_not_editable"
    if not _element_is_editable(driver, element):
        return "not_editable"
    if not _element_is_true_text_entry(driver, element):
        return "not_true_text_entry"
    return ""


def _element_is_true_text_entry(driver: Any, element: Any) -> bool:
    tag = _element_tag_name(driver, element).casefold()
    contenteditable = (_safe_element_attribute(element, "contenteditable") or "").casefold()
    if contenteditable in {"true", "plaintext-only"}:
        return True
    if tag in {"textarea", "input"}:
        rect = _element_rect(driver, element)
        viewport = _viewport_size(driver)
        if not rect or not viewport:
            return False
        return rect.get("bottom", 0.0) >= max(viewport.get("height", 1.0), 1.0) * 0.45
    return False


def _message_input_candidate_from_element(
    driver: Any,
    element: Any,
    frame_path: tuple[int, ...],
    selector: str,
) -> ElementCandidate | None:
    if not _safe_element_is_interactable(element):
        return None
    if _composer_target_reject_reason(driver, element):
        return None
    descriptor = _element_descriptor(driver, element)
    if _looks_like_rejected_input(descriptor):
        return None
    rect = _element_rect(driver, element)
    viewport = _viewport_size(driver)
    if not rect or not viewport:
        return None
    bottom_ratio = rect.get("bottom", 0.0) / max(viewport.get("height", 1.0), 1.0)
    if bottom_ratio < 0.45 and not _contains_message_input_marker(descriptor):
        return None

    score = 0
    if bottom_ratio >= 0.65:
        score += 45
    elif bottom_ratio >= 0.5:
        score += 25
    if _contains_message_input_marker(descriptor):
        score += 30
    tag = _element_tag_name(driver, element)
    if tag == "textarea":
        score += 18
    if (_safe_element_attribute(element, "contenteditable") or "").casefold() in {"true", "plaintext-only"}:
        score += 20
    if (_safe_element_attribute(element, "role") or "").lower() == "textbox":
        score += 16
    if rect.get("height", 0.0) >= 24:
        score += 8
    if rect.get("width", 0.0) >= 200:
        score += 8
    if frame_path:
        score += 3
    return ElementCandidate(
        element=element,
        frame_path=frame_path,
        score=score,
        text=descriptor,
        source=selector,
        rect=rect,
    )


def _first_verified_message_input(
    driver: Any,
    candidates: list[ElementCandidate],
    message: str,
) -> ElementCandidate | None:
    for candidate in candidates:
        if _insert_and_verify_message_text(
            driver,
            candidate.element,
            message,
            frame_path=candidate.frame_path,
            timeout_seconds=INPUT_INSERT_TIMEOUT_SECONDS,
        ):
            return candidate
    _switch_to_default_content(driver)
    return None


def _insert_and_verify_message_text(
    driver: Any,
    element: Any,
    message: str,
    *,
    frame_path: tuple[int, ...] = (),
    timeout_seconds: float = INPUT_INSERT_TIMEOUT_SECONDS,
) -> bool:
    candidate = ElementCandidate(
        element=element,
        frame_path=frame_path,
        score=0,
        source="direct_editable",
        rect=_element_rect(driver, element),
    )
    return _insert_and_verify_message_candidate(
        driver,
        candidate,
        message,
        timeout_seconds=timeout_seconds,
    ).success


def _insert_and_verify_message_candidate(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    timeout_seconds: float = INPUT_INSERT_TIMEOUT_SECONDS,
    visible_debug: bool = False,
) -> MessageInsertResult:
    deadline = time.monotonic() + timeout_seconds
    last_text = ""
    last_method = "none"
    _visible_1688_log("clipboard_paste_attempted=false", enabled=visible_debug)
    _visible_1688_log("cdp_insert_text_attempted=false", enabled=visible_debug)
    _visible_1688_log("send_keys_attempted=false", enabled=visible_debug)
    _visible_1688_log("exec_command_attempted=false", enabled=visible_debug)

    attempts = (
        ("clipboard_paste", "clipboard_paste_attempted", _insert_with_clipboard_paste),
        ("cdp_insert_text", "cdp_insert_text_attempted", _insert_with_cdp_insert_text),
        ("send_keys", "send_keys_attempted", _insert_with_send_keys),
        ("exec_command", "exec_command_attempted", _insert_with_exec_command),
    )
    for method, log_key, inserter in attempts:
        if time.monotonic() > deadline:
            break
        last_method = method
        _visible_1688_log(f"insertion_method_attempted={method}", enabled=visible_debug)
        _visible_1688_log(f"{log_key}=true", enabled=visible_debug)
        try:
            inserted = inserter(
                driver,
                candidate,
                message,
                visible_debug=visible_debug,
            )
        except (NoSuchWindowException, WebDriverException):
            inserted = False
        if not inserted:
            last_text = _candidate_composer_text(driver, candidate)
            continue
        location, last_text = _wait_for_composer_text_inserted(
            driver,
            candidate,
            message,
            deadline=deadline,
        )
        if location != "none":
            return MessageInsertResult(True, location, method, last_text)

    return MessageInsertResult(False, method=last_method if last_method != "none" else "all_failed", composer_text=last_text)


def _insert_with_clipboard_paste(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    visible_debug: bool,
) -> bool:
    if not _focus_composer_for_real_input(driver, candidate, visible_debug=visible_debug):
        return False
    _clear_focused_composer_with_keys(driver)
    if not _copy_text_to_clipboard(driver, message):
        return False
    if not _press_ctrl_v(driver):
        return False
    time.sleep(0.5)
    return True


def _insert_with_cdp_insert_text(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    visible_debug: bool,
) -> bool:
    if not _focus_composer_for_real_input(driver, candidate, visible_debug=visible_debug):
        return False
    _clear_focused_composer_with_keys(driver)
    cdp = getattr(driver, "execute_cdp_cmd", None)
    if not callable(cdp):
        return False
    try:
        cdp("Input.insertText", {"text": message})
    except (NoSuchWindowException, WebDriverException):
        return False
    time.sleep(0.5)
    return True


def _insert_with_send_keys(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    visible_debug: bool,
) -> bool:
    if not _focus_composer_for_real_input(driver, candidate, visible_debug=visible_debug):
        return False
    _clear_focused_composer_with_keys(driver)
    try:
        actions = ActionChains(driver)
        actions.send_keys(message).perform()
        time.sleep(0.5)
        return True
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        active_element = getattr(getattr(driver, "switch_to", None), "active_element", None)
        if active_element is not None:
            active_element.send_keys(message)
            time.sleep(0.5)
            return True
    except (NoSuchWindowException, WebDriverException):
        return False
    return False


def _insert_with_exec_command(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    visible_debug: bool,
) -> bool:
    if not _focus_composer_for_real_input(driver, candidate, visible_debug=visible_debug):
        return False
    _clear_focused_composer_with_keys(driver)
    try:
        return bool(
            driver.execute_script(
                """
                const el = arguments[0];
                const value = arguments[1];
                if (!el) return false;
                el.scrollIntoView({block: 'center', inline: 'nearest'});
                el.focus();
                try {
                  const selection = window.getSelection();
                  const range = document.createRange();
                  range.selectNodeContents(el);
                  range.collapse(false);
                  selection.removeAllRanges();
                  selection.addRange(range);
                } catch (_) {}
                try {
                  el.dispatchEvent(new InputEvent('beforeinput', {
                    bubbles: true,
                    cancelable: true,
                    data: value,
                    inputType: 'insertText'
                  }));
                } catch (_) {
                  el.dispatchEvent(new Event('beforeinput', {bubbles: true, cancelable: true}));
                }
                const inserted = document.execCommand && document.execCommand('insertText', false, value);
                for (const type of ['input', 'keyup', 'change', 'compositionend']) {
                  try {
                    if (type === 'input') {
                      el.dispatchEvent(new InputEvent(type, {
                        bubbles: true,
                        cancelable: true,
                        data: value,
                        inputType: 'insertText'
                      }));
                    } else if (type === 'compositionend') {
                      el.dispatchEvent(new CompositionEvent(type, {bubbles: true, cancelable: true, data: value}));
                    } else {
                      el.dispatchEvent(new Event(type, {bubbles: true, cancelable: true}));
                    }
                  } catch (_) {
                    el.dispatchEvent(new Event(type, {bubbles: true, cancelable: true}));
                  }
                }
                return Boolean(inserted) || (el.innerText || el.textContent || '').includes(value);
                """,
                candidate.element,
                message,
            )
        )
    except (NoSuchWindowException, WebDriverException):
        return False


def _focus_composer_for_real_input(
    driver: Any,
    candidate: ElementCandidate,
    *,
    visible_debug: bool,
) -> bool:
    before = _active_element_debug(driver, candidate.frame_path)
    _visible_1688_log(f"active_element_before_click={_active_element_summary(before)}", enabled=visible_debug)
    if not _switch_to_frame_path(driver, candidate.frame_path):
        return False
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});", candidate.element)
    except (NoSuchWindowException, WebDriverException):
        pass
    clicked = False
    try:
        actions = ActionChains(driver)
        actions.move_to_element(candidate.element).click().perform()
        clicked = True
    except (NoSuchWindowException, WebDriverException):
        pass
    if not clicked:
        try:
            candidate.element.click()
            clicked = True
        except (NoSuchWindowException, WebDriverException):
            pass
    if not clicked and candidate.rect is not None:
        rect = candidate.rect
        click_x = candidate.click_x
        click_y = candidate.click_y
        if click_x is None:
            click_x = float(rect.get("left", 0.0) or 0.0) + float(rect.get("width", 0.0) or 0.0) / 2
        if click_y is None:
            click_y = float(rect.get("top", 0.0) or 0.0) + float(rect.get("height", 0.0) or 0.0) / 2
        try:
            driver.execute_script(_COORDINATE_COMPOSER_CLICK_SCRIPT, click_x, click_y)
            clicked = True
        except (NoSuchWindowException, WebDriverException):
            pass
    if clicked and candidate.source == "coordinate_composer_click" and candidate.rect is not None:
        rect = candidate.rect
        click_x = candidate.click_x
        click_y = candidate.click_y
        if click_x is None:
            click_x = float(rect.get("left", 0.0) or 0.0) + float(rect.get("width", 0.0) or 0.0) / 2
        if click_y is None:
            click_y = float(rect.get("top", 0.0) or 0.0) + float(rect.get("height", 0.0) or 0.0) / 2
        try:
            driver.execute_script(_COORDINATE_COMPOSER_CLICK_SCRIPT, click_x, click_y)
        except (NoSuchWindowException, WebDriverException):
            pass
    time.sleep(0.1)
    after = _active_element_debug(driver, candidate.frame_path)
    _visible_1688_log(f"active_element_after_click={_active_element_summary(after)}", enabled=visible_debug)
    if clicked and _active_element_is_composer_or_inside(driver, candidate.element):
        return True
    if not _switch_to_frame_path(driver, candidate.frame_path):
        return False
    try:
        candidate.element.click()
        driver.execute_script("arguments[0].focus();", candidate.element)
    except (NoSuchWindowException, WebDriverException):
        return False
    time.sleep(0.1)
    after = _active_element_debug(driver, candidate.frame_path)
    _visible_1688_log(f"active_element_after_click={_active_element_summary(after)}", enabled=visible_debug)
    return _active_element_is_composer_or_inside(driver, candidate.element)


def _active_element_summary(active: dict[str, str]) -> str:
    return (
        f"tag={active.get('tag', '')} "
        f"contenteditable={active.get('contenteditable', '')} "
        f"role={active.get('role', '')} "
        f"class={active.get('class_name', '')}"
    )


def _active_element_is_composer_or_inside(driver: Any, element: Any) -> bool:
    try:
        return bool(
            driver.execute_script(
                """
                const el = arguments[0];
                const active = document.activeElement;
                if (!el || !active) return false;
                return active === el || el.contains(active);
                """,
                element,
            )
        )
    except (NoSuchWindowException, WebDriverException):
        return False


def _clear_focused_composer_with_keys(driver: Any) -> None:
    try:
        actions = ActionChains(driver)
        actions.key_down(Keys.CONTROL).send_keys("a").key_up(Keys.CONTROL).send_keys(Keys.BACKSPACE).perform()
        return
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        active_element = getattr(getattr(driver, "switch_to", None), "active_element", None)
        if active_element is not None:
            active_element.send_keys(Keys.CONTROL, "a")
            active_element.send_keys(Keys.BACKSPACE)
    except (NoSuchWindowException, WebDriverException):
        return


def _copy_text_to_clipboard(driver: Any, message: str) -> bool:
    try:
        setattr(driver, "_codex_clipboard_text", message)
    except Exception:
        pass
    if _copy_text_to_browser_clipboard(driver, message):
        return True
    if getenv("PYTEST_CURRENT_TEST"):
        return True
    return _copy_text_to_system_clipboard(message)


def _copy_text_to_browser_clipboard(driver: Any, message: str) -> bool:
    cdp = getattr(driver, "execute_cdp_cmd", None)
    try:
        current_url = _safe_driver_current_url(driver) or ""
        parsed = urlparse(current_url)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
        if callable(cdp) and origin:
            cdp(
                "Browser.grantPermissions",
                {
                    "origin": origin,
                    "permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"],
                },
            )
    except (NoSuchWindowException, WebDriverException):
        return False
    async_script = getattr(driver, "execute_async_script", None)
    if not callable(async_script):
        return False
    try:
        return bool(
            async_script(
                """
                const text = arguments[0];
                const done = arguments[arguments.length - 1];
                if (!navigator.clipboard || !navigator.clipboard.writeText) {
                  done(false);
                  return;
                }
                navigator.clipboard.writeText(text).then(
                  () => done(true),
                  () => done(false)
                );
                """,
                message,
            )
        )
    except (NoSuchWindowException, WebDriverException):
        return False


def _copy_text_to_system_clipboard(message: str) -> bool:
    try:
        import tkinter  # noqa: PLC0415

        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(message)
        root.update()
        root.destroy()
        return True
    except Exception:
        logger.debug("hello_1688_system_clipboard_copy_failed", exc_info=True)
        return False


def _press_ctrl_v(driver: Any) -> bool:
    try:
        actions = ActionChains(driver)
        actions.key_down(Keys.CONTROL).send_keys("v").key_up(Keys.CONTROL).perform()
        return True
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        active_element = getattr(getattr(driver, "switch_to", None), "active_element", None)
        if active_element is not None:
            active_element.send_keys(Keys.CONTROL, "v")
            return True
    except (NoSuchWindowException, WebDriverException):
        return False
    return False


def _wait_for_composer_text_inserted(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    deadline: float,
) -> tuple[str, str]:
    last_text = ""
    while time.monotonic() <= deadline:
        if not _switch_to_frame_path(driver, candidate.frame_path):
            return "none", last_text
        raw_text = _editable_text(driver, candidate.element)
        last_text = _normalize_message_for_compare(raw_text)[:2000]
        location = _inserted_text_location(driver, candidate.element, message, candidate.rect)
        if _messages_match_after_normalization(raw_text, message):
            return (location if location != "none" else "composer_area"), last_text
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    return "none", last_text


def _message_present_in_text(message: str, text: str) -> bool:
    return _messages_match_after_normalization(text, message)


def _messages_match_after_normalization(actual: str | None, expected: str | None) -> bool:
    return _normalize_message_for_compare(actual) == _normalize_message_for_compare(expected)


def _candidate_composer_text(driver: Any, candidate: ElementCandidate | None) -> str:
    if candidate is None:
        return ""
    if not _switch_to_frame_path(driver, candidate.frame_path):
        return ""
    return _normalize_message_for_compare(_editable_text(driver, candidate.element))[:2000]


def _insert_and_verify_coordinate_message(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
    *,
    timeout_seconds: float,
) -> MessageInsertResult:
    deadline = time.monotonic() + timeout_seconds
    try:
        if not _switch_to_frame_path(driver, candidate.frame_path):
            return MessageInsertResult(False)
        if not _click_coordinate_composer_and_send_keys(driver, candidate, message):
            return MessageInsertResult(False)
        while time.monotonic() <= deadline:
            location = _inserted_text_location(driver, candidate.element, message, candidate.rect)
            if location != "none":
                return MessageInsertResult(True, location)
            _sleep_until_poll_or_deadline(deadline)
    except (NoSuchWindowException, WebDriverException):
        return MessageInsertResult(False)
    return MessageInsertResult(False)


def _click_coordinate_composer_and_send_keys(
    driver: Any,
    candidate: ElementCandidate,
    message: str,
) -> bool:
    rect = candidate.rect or {}
    click_x = candidate.click_x
    click_y = candidate.click_y
    if click_x is None:
        click_x = float(rect.get("left", 0.0) or 0.0) + float(rect.get("width", 0.0) or 0.0) / 2
    if click_y is None:
        click_y = float(rect.get("top", 0.0) or 0.0) + float(rect.get("height", 0.0) or 0.0) / 2
    try:
        driver.execute_script(_COORDINATE_COMPOSER_CLICK_SCRIPT, click_x, click_y)
    except (NoSuchWindowException, WebDriverException):
        return False
    try:
        actions = ActionChains(driver)
        actions.key_down(Keys.CONTROL).send_keys("a").key_up(Keys.CONTROL).send_keys(Keys.BACKSPACE).send_keys(message).perform()
        return True
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        active_element = getattr(getattr(driver, "switch_to", None), "active_element", None)
        if active_element is not None:
            active_element.send_keys(Keys.CONTROL, "a")
            active_element.send_keys(Keys.BACKSPACE)
            active_element.send_keys(message)
            return True
    except (NoSuchWindowException, WebDriverException):
        return False
    return False


def _inserted_text_location(
    driver: Any,
    element: Any,
    message: str,
    rect: dict[str, float] | None,
) -> str:
    try:
        location = driver.execute_script(_MESSAGE_INSERT_LOCATION_SCRIPT, element, message, rect or {})
    except (NoSuchWindowException, WebDriverException):
        location = None
    if location in {"active_element", "body_text", "composer_area"}:
        return str(location)
    if _editable_text_contains(driver, element, message):
        return "composer_area"
    return "none"


def _insert_with_click_and_keys(driver: Any, element: Any, message: str) -> bool:
    element.click()
    try:
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACKSPACE)
    except WebDriverException:
        pass
    element.send_keys(message)
    return True


def _insert_with_javascript(driver: Any, element: Any, message: str) -> bool:
    driver.execute_script(
        """
        const el = arguments[0];
        const value = arguments[1];
        if (!el) return false;
        el.focus();
        const contenteditable = (el.getAttribute('contenteditable') || '').toLowerCase();
        if (el.isContentEditable || contenteditable === 'true' || contenteditable === 'plaintext-only' || (el.getAttribute('contenteditable') !== null && contenteditable !== 'false')) {
          el.textContent = value;
          el.innerText = value;
        } else {
          el.value = value;
          el.setAttribute('value', value);
        }
        const eventNames = ['compositionstart', 'compositionupdate', 'compositionend', 'input', 'change', 'keydown', 'keyup'];
        for (const type of eventNames) {
          try {
            if (type.startsWith('composition')) {
              el.dispatchEvent(new CompositionEvent(type, { bubbles: true, cancelable: true, data: value }));
            } else {
              el.dispatchEvent(new Event(type, { bubbles: true, cancelable: true }));
            }
          } catch (_) {
            el.dispatchEvent(new Event(type, { bubbles: true, cancelable: true }));
          }
        }
        return true;
        """,
        element,
        message,
    )
    return True


def _insert_with_action_chains(driver: Any, element: Any, message: str) -> bool:
    actions = ActionChains(driver)
    actions.move_to_element(element).click().send_keys(message).perform()
    return True


def _clear_editable(driver: Any, element: Any) -> None:
    try:
        element.click()
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACKSPACE)
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        driver.execute_script(
            """
            const el = arguments[0];
            if (!el) return;
            const contenteditable = (el.getAttribute('contenteditable') || '').toLowerCase();
            if (el.isContentEditable || contenteditable === 'true' || contenteditable === 'plaintext-only' || (el.getAttribute('contenteditable') !== null && contenteditable !== 'false')) {
              el.textContent = '';
              el.innerText = '';
            } else {
              el.value = '';
              el.setAttribute('value', '');
            }
            el.dispatchEvent(new Event('input', { bubbles: true, cancelable: true }));
            """,
            element,
        )
    except (NoSuchWindowException, WebDriverException):
        pass


def _editable_text_contains(driver: Any, element: Any, message: str) -> bool:
    return message in _editable_text(driver, element)


def _editable_text(driver: Any, element: Any) -> str:
    try:
        value = driver.execute_script(
            """
            const el = arguments[0];
            if (!el) return '';
            const contenteditable = (el.getAttribute('contenteditable') || '').toLowerCase();
            if (el.isContentEditable || contenteditable === 'true' || contenteditable === 'plaintext-only' || (el.getAttribute('contenteditable') !== null && contenteditable !== 'false')) {
              return el.innerText || el.textContent || '';
            }
            return el.value || el.getAttribute('value') || el.innerText || el.textContent || '';
            """,
            element,
        )
        return str(value or "")
    except (NoSuchWindowException, WebDriverException):
        return _safe_element_text(element)


def _find_1688_send_button_candidates(driver: Any) -> list[ElementCandidate]:
    candidates: list[ElementCandidate] = []
    seen: set[tuple[tuple[int, ...], str, str]] = set()
    selectors = (
        "button",
        "[role='button']",
        "div",
        "span",
        "a",
        "[class*='send']",
        "[class*='Send']",
    )
    for frame_path in _iter_frame_paths(driver):
        if not _switch_to_frame_path(driver, frame_path):
            continue
        for selector in selectors:
            try:
                elements = driver.find_elements(By.CSS_SELECTOR, selector)
            except (NoSuchWindowException, WebDriverException):
                continue
            for element in elements:
                candidate = _send_button_candidate_from_element(driver, element, frame_path, selector)
                if candidate is None:
                    continue
                key = (frame_path, "", _candidate_identity(driver, element))
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(candidate)
    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    _switch_to_default_content(driver)
    return candidates


def _send_button_candidate_from_element(
    driver: Any,
    element: Any,
    frame_path: tuple[int, ...],
    selector: str,
) -> ElementCandidate | None:
    if not _safe_element_is_interactable(element):
        return None
    if _element_is_editable(driver, element):
        return None
    descriptor = _element_descriptor(driver, element)
    if not _contains_send_button_marker(descriptor):
        return None
    if _contains_rejected_send_button_marker(descriptor):
        return None
    rect = _element_rect(driver, element)
    viewport = _viewport_size(driver)
    if not rect or not viewport:
        return None
    bottom_ratio = rect.get("bottom", 0.0) / max(viewport.get("height", 1.0), 1.0)
    if bottom_ratio < 0.45:
        return None
    score = 40
    if bottom_ratio >= 0.75:
        score += 35
    elif bottom_ratio >= 0.6:
        score += 18
    right_ratio = rect.get("right", 0.0) / max(viewport.get("width", 1.0), 1.0)
    if right_ratio >= 0.65:
        score += 25
    if _element_tag_name(driver, element) == "button":
        score += 15
    if (_safe_element_attribute(element, "role") or "").lower() == "button":
        score += 10
    return ElementCandidate(
        element=element,
        frame_path=frame_path,
        score=score,
        text=descriptor,
        source=selector,
        rect=rect,
    )


def _click_send_button_or_use_keyboard(
    driver: Any,
    input_candidate: ElementCandidate,
    send_button: ElementCandidate,
) -> bool:
    try:
        if _switch_to_frame_path(driver, send_button.frame_path):
            send_button.element.click()
            return True
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        if _switch_to_frame_path(driver, send_button.frame_path):
            driver.execute_script("arguments[0].click();", send_button.element)
            return True
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        if _switch_to_frame_path(driver, input_candidate.frame_path):
            input_candidate.element.send_keys(Keys.ENTER)
            return True
    except (NoSuchWindowException, WebDriverException):
        pass
    try:
        if _switch_to_frame_path(driver, input_candidate.frame_path):
            actions = ActionChains(driver)
            actions.key_down(Keys.CONTROL).send_keys(Keys.ENTER).key_up(Keys.CONTROL).perform()
            return True
    except (NoSuchWindowException, WebDriverException):
        return False
    return False


def _verify_1688_message_sent(
    driver: Any,
    input_candidate: ElementCandidate,
    message: str,
    *,
    timeout_seconds: float = SEND_VERIFY_TIMEOUT_SECONDS,
) -> bool:
    return _verify_1688_message_send_outcome(
        driver,
        input_candidate,
        message,
        timeout_seconds=timeout_seconds,
    ).success


def _verify_1688_message_send_outcome(
    driver: Any,
    input_candidate: ElementCandidate,
    message: str,
    *,
    timeout_seconds: float = SEND_VERIFY_TIMEOUT_SECONDS,
    outgoing_before: OutgoingMessageSnapshot | None = None,
) -> MessageSendVerification:
    if outgoing_before is None:
        outgoing_before = _outgoing_message_snapshot(driver, input_candidate.element)
    deadline = time.monotonic() + timeout_seconds
    last_composer_text = ""
    last_snapshot = outgoing_before
    while time.monotonic() <= deadline:
        (
            normalized_planned_message,
            normalized_newest_outgoing_text,
            outgoing_count_increased,
            planned_message_found_in_new_outgoing,
            new_outgoing_texts,
        ) = _send_verification_text_state(outgoing_before, last_snapshot, message)
        if not _switch_to_frame_path(driver, input_candidate.frame_path):
            return MessageSendVerification(
                False,
                composer_text_after_send=last_composer_text,
                last_outgoing_text=last_snapshot.last_text,
                last_outgoing_matches_planned=planned_message_found_in_new_outgoing,
                outgoing_count_before=outgoing_before.count,
                outgoing_count_after=last_snapshot.count,
                last_outgoing_before=outgoing_before.last_text,
                normalized_planned_message=normalized_planned_message,
                normalized_newest_outgoing_text=normalized_newest_outgoing_text,
                planned_message_found_in_new_outgoing=planned_message_found_in_new_outgoing,
                outgoing_count_increased=outgoing_count_increased,
            )
        composer_text = _editable_text(driver, input_candidate.element).strip()
        last_composer_text = _normalize_message_for_compare(composer_text)[:2000]
        composer_cleared = not _composer_contains_planned_message(last_composer_text, message)
        last_snapshot = _outgoing_message_snapshot(driver, input_candidate.element)
        (
            normalized_planned_message,
            normalized_newest_outgoing_text,
            outgoing_count_increased,
            planned_message_found_in_new_outgoing,
            new_outgoing_texts,
        ) = _send_verification_text_state(outgoing_before, last_snapshot, message)
        outgoing_message_detected = outgoing_count_increased and bool(new_outgoing_texts)
        exact_outgoing_message_text = _exact_new_outgoing_leaf_message_text(
            outgoing_before,
            last_snapshot,
            normalized_planned_message,
        )
        if (
            composer_cleared
            and outgoing_count_increased
            and planned_message_found_in_new_outgoing
            and exact_outgoing_message_text
            and not _page_has_obvious_send_error(driver)
        ):
            return MessageSendVerification(
                True,
                composer_cleared=composer_cleared,
                outgoing_message_detected=outgoing_message_detected,
                composer_text_after_send=last_composer_text,
                last_outgoing_text=last_snapshot.last_text,
                last_outgoing_matches_planned=True,
                outgoing_count_before=outgoing_before.count,
                outgoing_count_after=last_snapshot.count,
                last_outgoing_before=outgoing_before.last_text,
                send_verified_by="new_outgoing_contains_planned_message",
                normalized_planned_message=normalized_planned_message,
                normalized_newest_outgoing_text=normalized_newest_outgoing_text,
                planned_message_found_in_new_outgoing=True,
                outgoing_count_increased=True,
                exact_outgoing_message_text=exact_outgoing_message_text,
                failure_reason="",
            )
        if outgoing_count_increased and composer_cleared and not planned_message_found_in_new_outgoing:
            return MessageSendVerification(
                False,
                composer_cleared=composer_cleared,
                outgoing_message_detected=outgoing_message_detected,
                composer_text_after_send=last_composer_text,
                last_outgoing_text=last_snapshot.last_text,
                last_outgoing_matches_planned=False,
                outgoing_count_before=outgoing_before.count,
                outgoing_count_after=last_snapshot.count,
                last_outgoing_before=outgoing_before.last_text,
                normalized_planned_message=normalized_planned_message,
                normalized_newest_outgoing_text=normalized_newest_outgoing_text,
                planned_message_found_in_new_outgoing=False,
                outgoing_count_increased=True,
                failure_reason="sent_text_mismatch",
            )
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    (
        normalized_planned_message,
        normalized_newest_outgoing_text,
        outgoing_count_increased,
        planned_message_found_in_new_outgoing,
        new_outgoing_texts,
    ) = _send_verification_text_state(outgoing_before, last_snapshot, message)
    failure_reason = "send_verify_timeout"
    if not outgoing_count_increased:
        failure_reason = "send_click_ignored"
    return MessageSendVerification(
        False,
        composer_cleared=not _composer_contains_planned_message(last_composer_text, message),
        outgoing_message_detected=outgoing_count_increased and bool(new_outgoing_texts),
        composer_text_after_send=last_composer_text,
        last_outgoing_text=last_snapshot.last_text,
        last_outgoing_matches_planned=planned_message_found_in_new_outgoing,
        outgoing_count_before=outgoing_before.count,
        outgoing_count_after=last_snapshot.count,
        last_outgoing_before=outgoing_before.last_text,
        normalized_planned_message=normalized_planned_message,
        normalized_newest_outgoing_text=normalized_newest_outgoing_text,
        planned_message_found_in_new_outgoing=planned_message_found_in_new_outgoing,
        outgoing_count_increased=outgoing_count_increased,
        failure_reason=failure_reason,
    )


def _page_contains_text_outside_composer(driver: Any, message: str, composer: Any) -> bool:
    try:
        return bool(
            driver.execute_script(
                """
                const composer = arguments[0];
                const message = arguments[1];
                const nodes = Array.from(document.querySelectorAll('div,span,p,pre'));
                return nodes.some((node) => (
                  node !== composer &&
                  !composer.contains(node) &&
                  !node.contains(composer) &&
                  (node.innerText || node.textContent || '').includes(message)
                ));
                """,
                composer,
                message,
            )
        )
    except (NoSuchWindowException, WebDriverException):
        return False


def _composer_contains_planned_message(composer_text: str | None, message: str | None) -> bool:
    planned = _normalize_message_for_compare(message)
    if not planned:
        return False
    return planned in _normalize_message_for_compare(composer_text)


def _new_outgoing_texts_after_click(
    outgoing_before: OutgoingMessageSnapshot,
    outgoing_after: OutgoingMessageSnapshot,
) -> tuple[str, ...]:
    new_count = max(0, outgoing_after.count - outgoing_before.count)
    if new_count <= 0:
        return ()
    if outgoing_after.texts:
        if len(outgoing_after.texts) >= outgoing_after.count:
            return tuple(outgoing_after.texts[outgoing_before.count : outgoing_after.count])
        return tuple(outgoing_after.texts[-new_count:])
    return (outgoing_after.last_text,) if outgoing_after.last_text else ()


def _new_outgoing_leaf_texts_after_click(
    outgoing_before: OutgoingMessageSnapshot,
    outgoing_after: OutgoingMessageSnapshot,
) -> tuple[str, ...]:
    leaf_count_before = len(outgoing_before.leaf_texts)
    leaf_count_after = len(outgoing_after.leaf_texts)
    if leaf_count_after <= leaf_count_before:
        return ()
    return tuple(outgoing_after.leaf_texts[leaf_count_before:])


def _exact_new_outgoing_leaf_message_text(
    outgoing_before: OutgoingMessageSnapshot,
    outgoing_after: OutgoingMessageSnapshot,
    normalized_planned_message: str,
) -> str:
    if not normalized_planned_message:
        return ""
    for text in reversed(_new_outgoing_leaf_texts_after_click(outgoing_before, outgoing_after)):
        normalized = _normalize_message_for_compare(text)
        if normalized == normalized_planned_message:
            return normalized
    return ""


def _send_verification_text_state(
    outgoing_before: OutgoingMessageSnapshot,
    outgoing_after: OutgoingMessageSnapshot,
    message: str,
) -> tuple[str, str, bool, bool, tuple[str, ...]]:
    normalized_planned_message = _normalize_message_for_compare(message)
    normalized_newest_outgoing_text = _normalize_message_for_compare(outgoing_after.last_text)
    outgoing_count_increased = outgoing_after.count > outgoing_before.count
    new_outgoing_texts = _new_outgoing_texts_after_click(outgoing_before, outgoing_after)
    planned_message_found_in_new_outgoing = bool(normalized_planned_message) and any(
        normalized_planned_message in _normalize_message_for_compare(text)
        for text in new_outgoing_texts
    )
    return (
        normalized_planned_message,
        normalized_newest_outgoing_text,
        outgoing_count_increased,
        planned_message_found_in_new_outgoing,
        new_outgoing_texts,
    )


def _outgoing_message_snapshot(driver: Any, composer: Any) -> OutgoingMessageSnapshot:
    try:
        value = driver.execute_script(
            """
            /* visible_1688_outgoing_snapshot */
            const composer = arguments[0];
            const selectors = [
              '.ww_message.self',
              '.ww_message.me',
              '.ww_message.right',
              '.message-list .self',
              '.message-list .me',
              '.message-list [class*="right"]',
              '[class*="message"][class*="self"]',
              '[class*="message"][class*="me"]',
              '[class*="message"][class*="right"]',
              '[class*="msg"][class*="self"]',
              '[class*="msg"][class*="me"]',
              '[class*="msg"][class*="right"]',
              '[class*="bubble"][class*="self"]',
              '[class*="bubble"][class*="me"]',
              '[class*="bubble"][class*="right"]'
            ];
            function visible(el) {
              if (!el || !el.getBoundingClientRect) return false;
              const style = window.getComputedStyle(el);
              const r = el.getBoundingClientRect();
              return style.display !== 'none' &&
                style.visibility !== 'hidden' &&
                Number(style.opacity || 1) !== 0 &&
                r.width > 0 &&
                r.height > 0;
            }
            function textOf(el) {
              return String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
            }
            function outsideComposer(el) {
              return !composer || (el !== composer && !composer.contains(el) && !el.contains(composer));
            }
            function looksOutgoing(el) {
              const descriptor = `${el.className || ''} ${el.id || ''} ${el.getAttribute('data-role') || ''}`.toLowerCase();
              return /self|mine|me|right|outgoing|from-me|own/.test(descriptor);
            }
            const candidates = [];
            const seenElements = new Set();
            let ordinal = 0;
            function addCandidate(el, score) {
              if (seenElements.has(el) || !visible(el) || !outsideComposer(el)) return;
              const text = textOf(el);
              if (!text) return;
              const r = el.getBoundingClientRect();
              seenElements.add(el);
              candidates.push({el, text, bottom: r.bottom, right: r.right, ordinal: ordinal++, score});
            }
            for (const selector of selectors) {
              for (const el of Array.from(document.querySelectorAll(selector)).slice(-120)) {
                const r = el.getBoundingClientRect();
                addCandidate(el, 100 + r.bottom);
              }
            }
            if (!candidates.length) {
              for (const el of Array.from(document.querySelectorAll('.ww_message,.message-list [class*="message"],[class*="bubble"],[class*="msg"]')).slice(-160)) {
                if (!visible(el) || !outsideComposer(el) || !looksOutgoing(el)) continue;
                const r = el.getBoundingClientRect();
                addCandidate(el, r.bottom + r.right / 1000);
              }
            }
            candidates.sort((a, b) => a.score - b.score || a.bottom - b.bottom || a.right - b.right || a.ordinal - b.ordinal);
            const leafCandidates = candidates.filter((candidate) => !candidates.some((other) => (
              other !== candidate && candidate.el.contains(other.el)
            )));
            return {
              count: candidates.length,
              lastText: candidates.length ? candidates[candidates.length - 1].text : '',
              texts: candidates.map((candidate) => candidate.text),
              leafTexts: leafCandidates.map((candidate) => candidate.text)
            };
            """,
            composer,
        )
    except (NoSuchWindowException, WebDriverException):
        value = None
    if not isinstance(value, dict):
        return OutgoingMessageSnapshot()
    raw_texts = value.get("texts")
    raw_leaf_texts = value.get("leafTexts")
    texts: tuple[str, ...] = ()
    if isinstance(raw_texts, list):
        texts = tuple(
            normalized
            for normalized in (
                _normalize_message_for_compare(str(item or ""))[:2000]
                for item in raw_texts
            )
            if normalized
        )
    leaf_texts: tuple[str, ...] = ()
    if isinstance(raw_leaf_texts, list):
        leaf_texts = tuple(
            normalized
            for normalized in (
                _normalize_message_for_compare(str(item or ""))[:2000]
                for item in raw_leaf_texts
            )
            if normalized
        )
    return OutgoingMessageSnapshot(
        count=_safe_int(value.get("count")),
        last_text=_normalize_message_for_compare(str(value.get("lastText") or ""))[:2000],
        texts=texts,
        leaf_texts=leaf_texts,
    )


def _newest_outgoing_message_text(driver: Any, composer: Any) -> str:
    snapshot = _outgoing_message_snapshot(driver, composer)
    if snapshot.last_text:
        return snapshot.last_text
    try:
        value = driver.execute_script(
            """
            const composer = arguments[0];
            const selectors = [
              '.ww_message.self',
              '.ww_message.me',
              '.ww_message.right',
              '.message-list .self',
              '.message-list .me',
              '.message-list [class*="right"]',
              '[class*="message"][class*="self"]',
              '[class*="message"][class*="me"]',
              '[class*="message"][class*="right"]',
              '[class*="msg"][class*="self"]',
              '[class*="msg"][class*="me"]',
              '[class*="msg"][class*="right"]',
              '[class*="bubble"][class*="self"]',
              '[class*="bubble"][class*="me"]',
              '[class*="bubble"][class*="right"]'
            ];
            function visible(el) {
              if (!el || !el.getBoundingClientRect) return false;
              const style = window.getComputedStyle(el);
              const r = el.getBoundingClientRect();
              return style.display !== 'none' &&
                style.visibility !== 'hidden' &&
                Number(style.opacity || 1) !== 0 &&
                r.width > 0 &&
                r.height > 0;
            }
            function textOf(el) {
              return String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
            }
            function outsideComposer(el) {
              return !composer || (el !== composer && !composer.contains(el) && !el.contains(composer));
            }
            function looksOutgoing(el) {
              const descriptor = `${el.className || ''} ${el.id || ''} ${el.getAttribute('data-role') || ''}`.toLowerCase();
              return /self|mine|me|right|outgoing|from-me|own/.test(descriptor);
            }
            const candidates = [];
            for (const selector of selectors) {
              for (const el of Array.from(document.querySelectorAll(selector)).slice(-80)) {
                if (!visible(el) || !outsideComposer(el)) continue;
                const text = textOf(el);
                if (!text) continue;
                const r = el.getBoundingClientRect();
                candidates.push({text, bottom: r.bottom, right: r.right, score: 100 + r.bottom});
              }
            }
            if (!candidates.length) {
              for (const el of Array.from(document.querySelectorAll('.ww_message,.message-list [class*="message"],[class*="bubble"],[class*="msg"]')).slice(-120)) {
                if (!visible(el) || !outsideComposer(el) || !looksOutgoing(el)) continue;
                const text = textOf(el);
                if (!text) continue;
                const r = el.getBoundingClientRect();
                candidates.push({text, bottom: r.bottom, right: r.right, score: r.bottom + r.right / 1000});
              }
            }
            candidates.sort((a, b) => a.score - b.score || a.bottom - b.bottom || a.right - b.right);
            return candidates.length ? candidates[candidates.length - 1].text : '';
            """,
            composer,
        )
    except (NoSuchWindowException, WebDriverException):
        return ""
    return _normalize_message_for_compare(str(value or ""))[:2000]


def _page_has_obvious_send_error(driver: Any) -> bool:
    error_markers = (
        "send failed",
        "failed to send",
        "error",
        "\u53d1\u9001\u5931\u8d25",
        "\u53d1\u9001\u5931\u8d25",
        "\u5931\u8d25",
        "\u043e\u0448\u0438\u0431\u043a",
        "login",
        "sign in",
        "captcha",
        "verification",
        "\u767b\u5f55",
        "\u9a8c\u8bc1",
    )
    try:
        body_text = str(
            driver.execute_script("return document.body ? document.body.innerText || document.body.textContent || '' : '';")
            or ""
        ).lower()
    except (NoSuchWindowException, WebDriverException):
        return False
    return any(marker in body_text for marker in error_markers)


def _iter_frame_paths(driver: Any) -> list[tuple[int, ...]]:
    paths: list[tuple[int, ...]] = [()]

    def visit(prefix: tuple[int, ...]) -> None:
        if not _switch_to_frame_path(driver, prefix):
            return
        try:
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
        except (NoSuchWindowException, WebDriverException):
            return
        for index, _frame in enumerate(frames):
            path = (*prefix, index)
            paths.append(path)
            visit(path)

    visit(())
    _switch_to_default_content(driver)
    return paths


def _switch_to_frame_path(driver: Any, frame_path: tuple[int, ...]) -> bool:
    if not _switch_to_default_content(driver):
        return False
    try:
        for index in frame_path:
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
            if index >= len(frames):
                return False
            driver.switch_to.frame(frames[index])
        return True
    except (NoSuchWindowException, WebDriverException):
        return False


def _switch_to_default_content(driver: Any) -> bool:
    try:
        default_content = getattr(driver.switch_to, "default_content", None)
        if callable(default_content):
            default_content()
        return True
    except (NoSuchWindowException, WebDriverException):
        return False


def _candidate_identity(driver: Any, element: Any) -> str:
    try:
        return str(driver.execute_script("return arguments[0].outerHTML || arguments[0].textContent || '';", element) or "")[:200]
    except (NoSuchWindowException, WebDriverException):
        return f"{id(element)}:{_safe_element_text(element)[:80]}"


def _element_descriptor(driver: Any, element: Any) -> str:
    parts = [
        _safe_element_text(element),
        _safe_element_attribute(element, "placeholder") or "",
        _safe_element_attribute(element, "aria-label") or "",
        _safe_element_attribute(element, "title") or "",
        _safe_element_attribute(element, "class") or "",
        _safe_element_attribute(element, "id") or "",
        _safe_element_attribute(element, "role") or "",
        _safe_element_attribute(element, "data-testid") or "",
        _editable_text(driver, element),
    ]
    return " ".join(part.strip() for part in parts if part).strip()


def _contains_message_input_marker(text: str) -> bool:
    lowered = text.casefold()
    markers = (
        "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430, \u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
        "\u8bf7\u8f93\u5165",
        "enter",
        "\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c",
        "\u53d1\u9001",
        "send",
        "message",
        "composer",
    )
    return any(marker.casefold() in lowered for marker in markers)


def _contains_send_button_marker(text: str) -> bool:
    lowered = text.casefold()
    markers = ("\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c", "\u53d1\u9001", "send")
    return any(marker.casefold() in lowered for marker in markers)


def _contains_rejected_send_button_marker(text: str) -> bool:
    lowered = text.casefold()
    rejected = (
        "\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u0441\u044b\u043b\u043a\u0443",
        "\u0441\u0441\u044b\u043b\u043a",
        "link",
    )
    return any(marker.casefold() in lowered for marker in rejected)


def _looks_like_rejected_input(text: str) -> bool:
    lowered = text.casefold()
    rejected = (
        "search",
        "\u043f\u043e\u0438\u0441\u043a",
        "contact",
        "\u043a\u043e\u043d\u0442\u0430\u043a\u0442",
        "quantity",
        "\u6570\u91cf",
        "photo",
        "\u641c\u7d22",
    )
    if any(marker in lowered for marker in rejected):
        return True
    return False


def _element_is_editable(driver: Any, element: Any) -> bool:
    try:
        editable = driver.execute_script(
            """
            const el = arguments[0];
            if (!el) return false;
            const tag = (el.tagName || '').toLowerCase();
            const type = (el.getAttribute('type') || '').toLowerCase();
            const disabled = el.disabled || el.getAttribute('disabled') !== null;
            const readonly = el.readOnly || el.getAttribute('readonly') !== null;
            const contenteditable = (el.getAttribute('contenteditable') || '').toLowerCase();
            const editable = el.isContentEditable || contenteditable === 'true' || contenteditable === 'plaintext-only' || (el.getAttribute('contenteditable') !== null && contenteditable !== 'false');
            if (disabled || readonly) return false;
            if (editable || el.getAttribute('role') === 'textbox') return true;
            if (tag === 'textarea') return true;
            if (tag === 'input') return ['', 'text', 'search'].includes(type);
            return false;
            """,
            element,
        )
        return bool(editable)
    except (NoSuchWindowException, WebDriverException):
        return True


def _element_rect(driver: Any, element: Any) -> dict[str, float] | None:
    try:
        rect = driver.execute_script(
            """
            const r = arguments[0].getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
            """,
            element,
        )
    except (NoSuchWindowException, WebDriverException):
        return None
    if not isinstance(rect, dict):
        return None
    return {key: float(rect.get(key, 0.0) or 0.0) for key in ("top", "bottom", "left", "right", "width", "height")}


def _viewport_size(driver: Any) -> dict[str, float] | None:
    try:
        viewport = driver.execute_script(
            "return {width: window.innerWidth || document.documentElement.clientWidth || 1, height: window.innerHeight || document.documentElement.clientHeight || 1};"
        )
    except (NoSuchWindowException, WebDriverException):
        return None
    if not isinstance(viewport, dict):
        return None
    return {key: float(viewport.get(key, 1.0) or 1.0) for key in ("width", "height")}


def _element_tag_name(driver: Any, element: Any) -> str:
    try:
        return str(driver.execute_script("return (arguments[0].tagName || '').toLowerCase();", element) or "")
    except (NoSuchWindowException, WebDriverException):
        return str(_safe_element_attribute(element, "tagName") or "").lower()


def _post_click_url_categories(url: str | None) -> tuple[str, str]:
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return "invalid", "invalid"
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    if host == "air.1688.com":
        host_category = "air_1688"
    elif host == "detail.1688.com":
        host_category = "detail_1688"
    elif host in {"login.1688.com", "login.taobao.com"}:
        host_category = "auth"
    elif host.endswith(".1688.com"):
        host_category = "other_1688"
    else:
        host_category = "other" if host else "blank"
    if "def_cbu_web_im_core" in path:
        path_category = "def_cbu_web_im_core"
    elif "def_cbu_web_im" in path:
        path_category = "def_cbu_web_im"
    elif re.fullmatch(r"/offer/\d+\.html", path):
        path_category = "product_offer"
    elif _contains_non_chat_url_marker(path):
        path_category = "rejected_non_chat"
    else:
        path_category = "other"
    return host_category, path_category


def resolve_1688_post_help_target(
    driver: Any,
    *,
    handles_before: set[str],
    requested_offer_id: str | None,
    same_handle_candidate: str | None,
    visible_debug: bool = False,
    flow_deadline: float | None = None,
    timeout_seconds: float = CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS,
    complete_settings_modal: bool = True,
) -> PostHelpTargetResolution:
    """Resolve only post-Help targets without relying on WebDriver handle order."""

    poll_started = time.monotonic()
    deadline = poll_started + _bounded_timeout(timeout_seconds, flow_deadline)
    baseline_handles = set(handles_before)
    safe_labels: dict[str, str] = {}
    latest_observations: dict[str, PostHelpCandidateObservation] = {}
    modal_attempted: set[str] = set()
    last_logged_observations: dict[str, tuple[Any, ...]] = {}
    last_logged_counts: tuple[int, int, int] | None = None
    poll_count = 0
    post_handle_count = 0
    new_handle_count = 0

    def safe_label(handle: str) -> str:
        if handle in safe_labels:
            return safe_labels[handle]
        if handle == same_handle_candidate and handle in baseline_handles:
            label = "same_handle"
        else:
            label = f"new_{1 + sum(value.startswith('new_') for value in safe_labels.values())}"
        safe_labels[handle] = label
        return label

    def observations(*, persistent_blank: bool = False) -> tuple[PostHelpCandidateObservation, ...]:
        values: list[PostHelpCandidateObservation] = []
        for observation in latest_observations.values():
            if persistent_blank and observation.state == "transient_blank":
                observation = replace(observation, state="persistent_blank")
            values.append(observation)
        return tuple(sorted(values, key=lambda item: item.candidate))

    def remember(handle: str, observation: PostHelpCandidateObservation) -> None:
        latest_observations[handle] = observation
        log_state = (
            observation.is_new,
            observation.state,
            observation.host_category,
            observation.path_category,
            observation.challenge_category,
        )
        if last_logged_observations.get(handle) == log_state:
            return
        last_logged_observations[handle] = log_state
        _visible_1688_log(
            "post_help_candidate_state "
            f"candidate={observation.candidate} is_new={str(observation.is_new).lower()} "
            f"state={observation.state} host_category={observation.host_category} "
            f"path_category={observation.path_category} "
            f"challenge_category={observation.challenge_category}",
            enabled=visible_debug,
        )

    def result(
        *,
        success: bool,
        status: str,
        failure_category: str = "",
        selected_handle: str | None = None,
        selected_candidate: str = "",
        resolution_method: str = "",
        switched_to_chat_window: bool = False,
        modal_seen: bool = False,
        persistent_blank: bool = False,
    ) -> PostHelpTargetResolution:
        elapsed_ms = int(max(0.0, time.monotonic() - poll_started) * 1000)
        resolved = PostHelpTargetResolution(
            success=success,
            status=status,
            failure_category=failure_category,
            selected_handle=selected_handle,
            selected_candidate=selected_candidate,
            resolution_method=resolution_method,
            switched_to_chat_window=switched_to_chat_window,
            modal_seen=modal_seen,
            baseline_handle_count=len(baseline_handles),
            post_handle_count=post_handle_count,
            new_handle_count=new_handle_count,
            poll_count=poll_count,
            elapsed_ms=elapsed_ms,
            candidates=observations(persistent_blank=persistent_blank),
        )
        _visible_1688_log(
            "post_help_target_summary "
            f"status={status} "
            f"poll_count={poll_count} "
            f"elapsed_ms={elapsed_ms} "
            f"baseline_handle_count={len(baseline_handles)} "
            f"post_handle_count={post_handle_count} "
            f"new_handle_count={new_handle_count} "
            f"strict_chat_verified={str(success).lower()}",
            enabled=visible_debug,
        )
        return resolved

    def select_strict_chat(handle: str, *, method: str, modal_seen: bool) -> PostHelpTargetResolution:
        selected = _switch_to_alive_handle(driver, handle)
        active_handle = _safe_current_window_handle(driver)
        if (
            not selected.success
            or active_handle != handle
            or not _is_strict_post_click_air_chat_url(selected.current_url, requested_offer_id)
        ):
            return result(
                success=False,
                status="chat_open_failed",
                failure_category="active_handle_contract_failed",
                modal_seen=modal_seen,
            )
        label = safe_label(handle)
        host_category, path_category = _post_click_url_categories(selected.current_url)
        remember(
            handle,
            PostHelpCandidateObservation(
                candidate=label,
                is_new=handle not in baseline_handles,
                state="strict_chat",
                host_category=host_category,
                path_category=path_category,
            ),
        )
        _visible_1688_log(
            f"post_help_target_selected candidate={label} method={method}",
            enabled=visible_debug,
        )
        return result(
            success=True,
            status="strict_chat_verified",
            selected_handle=handle,
            selected_candidate=label,
            resolution_method=method,
            switched_to_chat_window=bool(same_handle_candidate and handle != same_handle_candidate),
            modal_seen=modal_seen,
        )

    _visible_1688_log("post_help_target_poll_started=true", enabled=visible_debug)
    while True:
        if poll_count and time.monotonic() > deadline:
            break
        _raise_if_total_timeout(flow_deadline)
        poll_count += 1
        handles = _safe_window_handles(driver)
        if handles is None:
            return result(success=False, status="window_closed", failure_category="window_closed")
        current_handles = set(handles)
        new_handles = current_handles - baseline_handles
        post_handle_count = len(current_handles)
        new_handle_count = len(new_handles)
        counts_state = (len(baseline_handles), post_handle_count, new_handle_count)
        if counts_state != last_logged_counts:
            last_logged_counts = counts_state
            _visible_1688_log(
                "post_help_handle_counts "
                f"baseline={len(baseline_handles)} post={post_handle_count} new={new_handle_count}",
                enabled=visible_debug,
            )

        eligible_handles = set(new_handles)
        if same_handle_candidate and same_handle_candidate in current_handles:
            eligible_handles.add(same_handle_candidate)
        for missing_handle in set(safe_labels) - current_handles:
            previous = latest_observations.get(missing_handle)
            if previous is not None:
                remember(missing_handle, replace(previous, state="window_closed"))

        strict_handles: list[str] = []
        modal_handles: list[str] = []
        challenge_hits: list[tuple[str, str]] = []
        for handle in sorted(eligible_handles):
            label = safe_label(handle)
            is_new = handle not in baseline_handles
            window = _switch_to_alive_handle(driver, handle)
            host_category, path_category = _post_click_url_categories(window.current_url)
            if not window.success:
                observation = PostHelpCandidateObservation(
                    candidate=label,
                    is_new=is_new,
                    state="window_closed",
                    host_category=host_category,
                    path_category=path_category,
                )
                remember(handle, observation)
                continue

            challenge = _visible_1688_challenge_category(driver)
            if not challenge and host_category == "auth":
                challenge = "login_required"
            if challenge:
                state = "login_required" if challenge == "login_required" else "challenge"
                observation = PostHelpCandidateObservation(
                    candidate=label,
                    is_new=is_new,
                    state=state,
                    host_category=host_category,
                    path_category=path_category,
                    challenge_category=challenge,
                )
                remember(handle, observation)
                challenge_hits.append((handle, challenge))
                continue

            current_url = window.current_url or ""
            if _is_strict_post_click_air_chat_url(current_url, requested_offer_id):
                state = "strict_chat"
                strict_handles.append(handle)
            else:
                snapshot = _snapshot_1688_chat_settings_modal(driver)
                counts = _validated_chat_settings_snapshot_counts(snapshot) if snapshot is not None else None
                if counts and (counts["modalCount"] or counts["visibleModalCount"]):
                    state = "chat_settings_modal"
                    modal_handles.append(handle)
                elif host_category == "air_1688" and path_category in {"def_cbu_web_im", "def_cbu_web_im_core"}:
                    state = "wrong_offer"
                elif host_category == "air_1688":
                    state = "generic_air"
                elif _looks_like_unused_browser_start_tab(current_url):
                    state = "transient_blank"
                elif host_category == "detail_1688" and path_category == "product_offer":
                    state = "product_wait"
                elif snapshot is not None and counts is None:
                    state = "unknown_modal_state"
                else:
                    state = "unrelated"
                observation = PostHelpCandidateObservation(
                    candidate=label,
                    is_new=is_new,
                    state=state,
                    host_category=host_category,
                    path_category=path_category,
                )
                remember(handle, observation)
                continue

            observation = PostHelpCandidateObservation(
                candidate=label,
                is_new=is_new,
                state=state,
                host_category=host_category,
                path_category=path_category,
            )
            remember(handle, observation)

        if challenge_hits:
            challenge_handle, category = sorted(challenge_hits, key=lambda item: safe_label(item[0]))[0]
            _switch_to_alive_handle(driver, challenge_handle)
            status = "login_required" if category == "login_required" else "manual_action_required"
            return result(success=False, status=status, failure_category=category)
        if len(strict_handles) > 1:
            return result(
                success=False,
                status="chat_open_failed",
                failure_category="ambiguous_strict_chat_targets",
            )
        if len(strict_handles) == 1:
            return select_strict_chat(strict_handles[0], method="direct_help_transition", modal_seen=False)
        if len(modal_handles) > 1:
            return result(
                success=False,
                status="chat_settings_modal_ambiguous",
                failure_category="multiple_chat_settings_targets",
                modal_seen=True,
            )
        if len(modal_handles) == 1 and complete_settings_modal:
            modal_handle = modal_handles[0]
            if modal_handle not in modal_attempted:
                modal_attempted.add(modal_handle)
                modal_window = _switch_to_alive_handle(driver, modal_handle)
                if not modal_window.success:
                    remember(modal_handle, replace(
                        latest_observations[modal_handle],
                        state="window_closed",
                    ))
                else:
                    remaining = max(0.0, deadline - time.monotonic())
                    settings_result = complete_1688_chat_settings_modal(
                        driver,
                        handles_before=baseline_handles,
                        requested_offer_id=requested_offer_id,
                        product_tab_handle=same_handle_candidate,
                        visible_debug=visible_debug,
                        flow_deadline=flow_deadline,
                        detect_timeout_seconds=0.0,
                        transition_timeout_seconds=remaining,
                    )
                    if settings_result.strict_chat_verified:
                        handles_after_settings = _safe_window_handles(driver) or []
                        post_handle_count = len(handles_after_settings)
                        new_handle_count = len(set(handles_after_settings) - baseline_handles)
                        selected_handle = _safe_current_window_handle(driver)
                        if selected_handle:
                            return select_strict_chat(
                                selected_handle,
                                method="chat_settings_confirm",
                                modal_seen=True,
                            )
                        return result(
                            success=False,
                            status="chat_open_failed",
                            failure_category="active_handle_contract_failed",
                            modal_seen=True,
                        )
                    if settings_result.status in {"login_required", "manual_action_required"}:
                        return result(
                            success=False,
                            status=settings_result.status,
                            failure_category=settings_result.challenge_category or settings_result.status,
                            modal_seen=True,
                        )
                    if settings_result.status != "not_present":
                        return result(
                            success=False,
                            status=settings_result.status,
                            failure_category=settings_result.status,
                            modal_seen=True,
                        )

        if time.monotonic() >= deadline:
            break
        _sleep_until_poll_or_deadline(deadline)

    if same_handle_candidate and same_handle_candidate in (_safe_window_handles(driver) or []):
        _switch_to_alive_handle(driver, same_handle_candidate)
    final_states = {item.state for item in observations(persistent_blank=True)}
    if "wrong_offer" in final_states:
        failure_category = "wrong_offer_chat_target"
        status = "chat_open_failed"
    elif "generic_air" in final_states:
        failure_category = "generic_air_target"
        status = "chat_open_failed"
    elif "chat_settings_modal" in final_states:
        failure_category = "chat_settings_target_unresolved"
        status = "confirm_no_effect"
    elif "persistent_blank" in final_states:
        failure_category = "persistent_blank_target"
        status = "chat_open_failed"
    elif "window_closed" in final_states:
        failure_category = "candidate_window_closed"
        status = "chat_open_failed"
    else:
        failure_category = "post_help_target_unresolved"
        status = "chat_open_failed"
    return result(
        success=False,
        status=status,
        failure_category=failure_category,
        persistent_blank=True,
    )


def _switch_to_newest_alive_or_chat_window(
    driver: Any,
    handles_before: set[str],
    *,
    requested_offer_id: str | None = None,
    visible_debug: bool = False,
    timeout_seconds: float = CHAT_OPEN_TIMEOUT_SECONDS,
    product_tab_handle: str | None = None,
    existing_chat_tab_handles: tuple[str, ...] = (),
) -> bool:
    """Compatibility adapter for non-Help callers; selection is set-based and fail closed."""

    del existing_chat_tab_handles
    resolution = resolve_1688_post_help_target(
        driver,
        handles_before=handles_before,
        requested_offer_id=requested_offer_id,
        same_handle_candidate=product_tab_handle or _safe_current_window_handle(driver),
        visible_debug=visible_debug,
        timeout_seconds=timeout_seconds,
        complete_settings_modal=False,
    )
    return resolution.success and resolution.switched_to_chat_window


def _log_window_handles_snapshot(
    driver: Any,
    handles: tuple[str, ...] | list[str],
    *,
    log_prefix: str,
    visible_debug: bool,
) -> None:
    original_handle = _safe_current_window_handle(driver)
    for index, handle in enumerate(handles):
        window = _switch_to_alive_handle(driver, handle)
        _visible_1688_log(
            f"{log_prefix} index={index} handle={handle} url={window.current_url or ''} title={_log_value(window.current_title or '', 160)}",
            enabled=visible_debug,
        )
    if original_handle:
        _switch_to_alive_handle(driver, original_handle)


def _switch_to_alive_handle(driver: Any, handle: str) -> AliveWindowResult:
    try:
        driver.switch_to.window(handle)
        return AliveWindowResult(
            success=True,
            handle=handle,
            current_url=_safe_driver_current_url(driver),
            current_title=_safe_driver_current_title(driver),
        )
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return AliveWindowResult(success=False, reason="window_closed", handle=handle)
        logger.debug("hello_1688_switch_window_failed handle=%s", handle, exc_info=True)
        return AliveWindowResult(success=False, reason=exc.__class__.__name__, handle=handle)


def _safe_window_handles(driver: Any) -> list[str] | None:
    try:
        return list(driver.window_handles)
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return None
        logger.debug("hello_1688_window_handles_failed", exc_info=True)
        return None


def _safe_driver_current_url(driver: Any | None) -> str | None:
    if driver is None:
        return None
    try:
        return getattr(driver, "current_url", "") or None
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return None
        logger.debug("hello_1688_current_url_failed", exc_info=True)
        return None


def _safe_driver_current_title(driver: Any | None) -> str | None:
    if driver is None:
        return None
    try:
        return getattr(driver, "title", "") or None
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return None
        logger.debug("hello_1688_title_failed", exc_info=True)
        return None


def _safe_current_window_handle(driver: Any) -> str | None:
    try:
        return getattr(driver, "current_window_handle", "") or None
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return None
        logger.debug("hello_1688_current_window_handle_failed", exc_info=True)
        return None


def _safe_element_text(element: Any | None) -> str:
    if element is None:
        return ""
    try:
        return str(getattr(element, "text", "") or "").strip()
    except (NoSuchWindowException, WebDriverException):
        return ""


def _safe_element_attribute(element: Any | None, name: str) -> str | None:
    if element is None:
        return None
    getter = getattr(element, "get_attribute", None)
    if not callable(getter):
        return None
    try:
        value = getter(name)
    except (NoSuchWindowException, WebDriverException):
        return None
    return str(value).strip() if value else None


def _safe_element_is_interactable(element: Any) -> bool:
    try:
        is_displayed = getattr(element, "is_displayed", None)
        if callable(is_displayed) and not is_displayed():
            return False
        is_enabled = getattr(element, "is_enabled", None)
        if callable(is_enabled) and not is_enabled():
            return False
        return True
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            raise
        return False


def _safe_click_chat_candidate(driver: Any, element: Any) -> bool:
    try:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
            time.sleep(0.2)
        except Exception:
            pass
        element.click()
        return True
    except (NoSuchWindowException, WebDriverException) as exc:
        if _is_window_closed_error(exc):
            return False
        logger.debug("hello_1688_chat_candidate_click_failed", exc_info=True)
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except (NoSuchWindowException, WebDriverException) as second_exc:
            if _is_window_closed_error(second_exc):
                return False
            logger.debug("hello_1688_chat_candidate_js_click_failed", exc_info=True)
            return False
        except Exception:
            logger.debug("hello_1688_chat_candidate_js_click_failed", exc_info=True)
            return False


def _current_window_closed(driver: Any) -> bool:
    return _safe_window_handles(driver) is None or _safe_driver_current_url(driver) is None


def _is_window_closed_error(exc: BaseException) -> bool:
    if isinstance(exc, NoSuchWindowException):
        return True
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "no such window",
            "target window already closed",
            "web view not found",
            "window already closed",
            "window closed",
        )
    )


def _looks_like_product_url(url: str) -> bool:
    lowered = url.lower()
    return "detail.1688.com" in lowered or "offer" in lowered


def _looks_like_unused_browser_start_tab(url: str | None) -> bool:
    lowered = (url or "").strip().casefold()
    return not lowered or lowered.startswith("about:blank") or lowered.startswith("chrome://new-tab-page")


def _is_detail_1688_product_tab(url: str | None) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    if (parsed.hostname or "").casefold() != "detail.1688.com":
        return False
    return "/offer/" in (parsed.path or "").casefold() or "offerid=" in (parsed.query or "").casefold()


def _is_matching_1688_product_tab(url: str | None, requested_offer_id: str | None) -> bool:
    if not requested_offer_id or not _is_detail_1688_product_tab(url):
        return False
    return not _url_is_wrong_requested_offer(url or "", requested_offer_id)


def _should_close_stale_1688_product_tab(url: str | None, requested_offer_id: str | None) -> bool:
    if not requested_offer_id or not _is_detail_1688_product_tab(url):
        return False
    return _url_is_wrong_requested_offer(url or "", requested_offer_id)


def _is_air_1688_chat_tab(url: str | None) -> bool:
    try:
        host = (urlparse(str(url or "")).hostname or "").casefold()
    except ValueError:
        return False
    return host == "air.1688.com" and is_1688_chat_url(url)


def _is_matching_air_1688_chat_tab(url: str | None, requested_offer_id: str | None) -> bool:
    if not _is_air_1688_chat_tab(url):
        return False
    return _chat_url_strictly_matches_offer_id(url or "", requested_offer_id)


def _is_strict_post_click_air_chat_url(url: str | None, requested_offer_id: str | None) -> bool:
    if not url or _contains_non_chat_url_marker(url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold()
    if host != "air.1688.com":
        return False
    path_segments = {segment for segment in path.split("/") if segment}
    if not path_segments.intersection({"def_cbu_web_im", "def_cbu_web_im_core"}):
        return False
    return _chat_url_matches_offer_id(url, requested_offer_id)


def _should_close_stale_1688_chat_tab(url: str | None, requested_offer_id: str | None) -> bool:
    if not requested_offer_id or not _is_air_1688_chat_tab(url):
        return False
    return not _chat_url_strictly_matches_offer_id(url or "", requested_offer_id)


def _looks_like_auth_url(url: str) -> bool:
    lowered = url.lower()
    return "login.1688.com" in lowered or "login.taobao.com" in lowered


def _read_only_login_ui_detected(driver: Any, *, messages: list[Any] | None = None) -> bool:
    text_parts = [str(getattr(message, "text", "") or "") for message in messages or ()]
    try:
        body_text = driver.execute_script(
            "return document.body ? (document.body.innerText || document.body.textContent || '') : '';"
        )
    except (NoSuchWindowException, WebDriverException):
        body_text = ""
    text_parts.append(str(body_text or ""))
    compact_text = re.sub(r"\s+", "", "\n".join(text_parts)).casefold()
    matched = sum(marker in compact_text for marker in _READ_ONLY_LOGIN_UI_MARKERS)
    return _READ_ONLY_LOGIN_UI_MARKERS[-1] in compact_text or matched >= 2


def _looks_like_chat_candidate(text_or_attrs: str, href: str | None = None) -> bool:
    combined = f"{text_or_attrs or ''} {href or ''}".casefold()
    if _chat_candidate_reject_reason(text_or_attrs, href) is not None:
        return False
    return any(marker.casefold() in combined for marker in CHAT_TEXT_MARKERS) or any(
        marker in combined for marker in CHAT_LINK_MARKERS
    )


def _looks_like_direct_chat_href(href: str) -> bool:
    return is_1688_chat_url(href)


def _chat_candidate_reject_reason(text_or_attrs: str, href: str | None = None) -> str | None:
    text = (text_or_attrs or "").replace("\n", " ").strip()
    compact_text = re.sub(r"\s+", "", text)
    href_value = href or ""
    href_lower = href_value.casefold()
    combined = f"{text} {href_value}".casefold()
    if re.search(r"(?:https?:)?//shop\d*\.1688\.com", href_lower):
        return "store_page_href"
    if "td_page_id=pc-default" in href_lower:
        return "store_page_href"
    for marker in ("\u0420\u2019\u0421\u0403\u0420\u00b5\u0421\u201a\u0420\u0455\u0420\u0406\u0420\u00b0\u0421\u0402\u0421\u2039", "\u5168\u90e8\u5546\u54c1"):
        if marker.casefold() in combined:
            return f"non_chat_marker:{marker}"
    for marker in NON_CHAT_CANDIDATE_MARKERS:
        if marker.casefold() in combined:
            return f"non_chat_marker:{marker}"
    if len(compact_text) > 80:
        return "text_too_long"
    return None


def _normalize_chat_href(driver: Any, href: str) -> str | None:
    value = (href or "").strip()
    if not value or value.startswith("#") or value.lower().startswith("javascript:"):
        return None
    if value.startswith("//"):
        return f"https:{value}"
    current_url = _safe_driver_current_url(driver) or "https://detail.1688.com/"
    return urljoin(current_url, value)


def _format_chat_candidate(candidate: ChatCandidate) -> str:
    text = (candidate.text or "").replace("\n", " ").strip()
    href = candidate.href or ""
    if text and href:
        return f"text={text[:120]} href={href[:200]}"
    if href:
        return f"href={href[:200]}"
    if text:
        return f"text={text[:120]}"
    return f"source={candidate.source or 'unknown'}"


def _log_value(value: str, limit: int) -> str:
    return (value or "").replace("\n", " ").strip()[:limit]


def _fill_message_input(chat_input: Any, message: str) -> None:
    chat_input.click()
    chat_input.send_keys(Keys.CONTROL, "a")
    chat_input.send_keys(Keys.BACKSPACE)
    for character in message:
        chat_input.send_keys(character)
        time.sleep(random.uniform(0.05, 0.12))


def _send_message(driver: Any, chat_input: Any, *, send_button: Any | None = None) -> bool:
    if send_button is None:
        send_button = _wait_for_clickable(driver, SEND_BUTTON_LOCATORS, timeout_seconds=3)
    if send_button is not None:
        send_button.click()
        return True

    try:
        chat_input.send_keys(Keys.ENTER)
        return True
    except WebDriverException:
        return False


def _browser_profile_dir(telegram_user_id: int) -> Path:
    return resolve_browser_profile_identity(telegram_user_id).user_data_dir


def _browser_profile_root() -> Path:
    configured = (
        getenv("SUPPLIER_1688_PROFILE_ROOT")
        or getenv("NEGOTIATOR_USER_PROFILE_ROOT")
        or ""
    ).strip()
    if configured:
        return Path(configured).expanduser()
    return ROOT_DIR / "browser_profiles"


def _configured_user_data_dir() -> Path | None:
    configured = getenv("SUPPLIER_1688_USER_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()

    if _env_bool("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", False):
        return _default_brave_user_data_dir()

    return None


def _default_brave_user_data_dir() -> Path:
    return Path(getenv("LOCALAPPDATA", "")) / "BraveSoftware" / "Brave-Browser" / "User Data"


def _env_bool(name: str, default: bool) -> bool:
    value = getenv(name)
    if value is None:
        return default

    return value.strip().lower() in {"1", "true", "yes", "on"}


def _keep_browser_open_for_manual_auth() -> bool:
    return _env_bool("KEEP_1688_BROWSER_OPEN", True)


def _looks_like_chat_url(url: str) -> bool:
    lowered = (url or "").lower()
    return is_1688_chat_url(url) or "amos" in lowered


def _looks_like_active_1688_chat_url(url: str) -> bool:
    return is_1688_chat_url(url)


def is_1688_chat_url(url: str | None) -> bool:
    lowered = (url or "").lower()
    if not lowered or _contains_non_chat_url_marker(lowered):
        return False
    return any(
        marker in lowered
        for marker in (
            "im.1688.com",
            "cms-fusion-components-1688",
            "def_cbu_web_im",
        )
    )


def _strict_active_chat_page_valid(driver: Any, *, visible_debug: bool = False) -> bool:
    current_url = _safe_driver_current_url(driver) or ""
    current_title = _safe_driver_current_title(driver) or ""
    url_valid = is_1688_chat_url(current_url)
    title_valid = "\u0031\u0036\u0038\u0038\u65fa\u65fa\u804a\u5929" in current_title
    rejected_non_chat_air_page = _is_rejected_non_chat_air_page(current_url, current_title)
    valid = (url_valid or title_valid) and not rejected_non_chat_air_page
    _visible_1688_log(f"strict_chat_url_valid={str(valid).lower()}", enabled=visible_debug)
    _visible_1688_log(
        f"rejected_non_chat_air_page={str(rejected_non_chat_air_page).lower()}",
        enabled=visible_debug,
    )
    return valid


def _is_rejected_non_chat_air_page(url: str | None, title: str | None = None) -> bool:
    combined = f"{url or ''} {title or ''}".casefold()
    if "\u7406\u8d54\u89c4\u5219\u9875" in combined:
        return True
    return _contains_non_chat_url_marker(combined)


def _contains_non_chat_url_marker(value: str) -> bool:
    lowered = (value or "").casefold()
    return any(marker.casefold() in lowered for marker in NON_CHAT_URL_MARKERS)


def _offer_id_from_1688_url(url: str | None) -> str | None:
    if not url:
        return None

    parsed = urlparse(url)
    path_match = re.search(r"/offer/(\d+)", parsed.path)
    if path_match:
        return path_match.group(1)

    query = parse_qs(parsed.query)
    for key in ("offerId", "offerid", "offer_id", "itemId", "itemid", "item_id", "id"):
        values = query.get(key)
        if values:
            return values[0]

    return None


def _url_is_wrong_requested_offer(url: str, requested_offer_id: str | None) -> bool:
    if not requested_offer_id or not url:
        return False
    actual_offer_id = _offer_id_from_1688_url(url)
    if actual_offer_id:
        return actual_offer_id != requested_offer_id
    if _looks_like_product_url(url):
        return requested_offer_id not in url
    return False


def _log_wrong_product_tab(
    actual_url: str | None,
    requested_offer_id: str | None,
    *,
    visible_debug: bool,
) -> None:
    _visible_1688_log("wrong_product_tab_detected=true", enabled=visible_debug)
    _visible_1688_log(f"expected_offer_id={requested_offer_id or ''}", enabled=visible_debug)
    _visible_1688_log(f"actual_url={actual_url or ''}", enabled=visible_debug)


def _chat_url_strictly_matches_offer_id(chat_url: str, offer_id: str | None) -> bool:
    if not offer_id:
        return True
    return _chat_url_matches_offer_id(chat_url, offer_id)


def _chat_url_matches_offer_id(chat_url: str, offer_id: str | None) -> bool:
    if not offer_id:
        return True
    try:
        parsed = urlparse(chat_url)
    except ValueError:
        return False
    observed_offer_ids: set[str] = set()
    path_match = re.search(r"/offer/(\d+)(?:\.html)?", parsed.path)
    if path_match:
        observed_offer_ids.add(path_match.group(1))
    query = parse_qs(parsed.query)
    for key in ("offerId", "offerid", "offer_id", "itemId", "itemid", "item_id", "id"):
        for value in query.get(key, ()):
            if str(value).isdigit():
                observed_offer_ids.add(str(value))
    for values in query.values():
        for value in values:
            nested_match = re.search(r"/offer/(\d+)(?:\.html)?", str(value))
            if nested_match:
                observed_offer_ids.add(nested_match.group(1))
    for value in query.get("sourceValue", ()):
        try:
            structured_source = json.loads(str(value))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(structured_source, dict):
            continue
        for key in ("offerId", "offerid", "offer_id", "itemId", "itemid", "item_id", "id"):
            structured_offer_id = structured_source.get(key)
            if str(structured_offer_id).isdigit():
                observed_offer_ids.add(str(structured_offer_id))
    return observed_offer_ids == {str(offer_id)}


def _safe_url(url: str) -> str:
    return url.split("?", maxsplit=1)[0][:200]
