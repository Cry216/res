from __future__ import annotations


# TODO: Verify these selectors against the real logged-in 1688 chat UI.
# 1688 changes chat markup frequently, so the controller tries these in order
# and then falls back to visible Chinese text extraction.
CHAT_MESSAGE_SELECTORS = (
    ".message-list .message-item",
    ".im-message",
    ".ww-message",
    "[class*='message']",
    "[class*='Message']",
)

CHAT_INPUT_SELECTORS = (
    "textarea",
    "textarea[placeholder*='\u8bf7\u8f93\u5165']",
    "textarea[placeholder*='\u6d88\u606f']",
    "textarea[placeholder*='\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430']",
    "textarea[placeholder*='\u0432\u0432\u0435\u0434\u0438\u0442\u0435']",
    "[contenteditable='true']",
    "[contenteditable='plaintext-only']",
    "[role='textbox']",
    "[placeholder*='\u8bf7\u8f93\u5165']",
    "[placeholder*='\u6d88\u606f']",
    "[placeholder*='\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430']",
    "[placeholder*='\u0432\u0432\u0435\u0434\u0438\u0442\u0435']",
    "[aria-label*='\u8bf7\u8f93\u5165']",
    "[aria-label*='\u6d88\u606f']",
    "[aria-label*='\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430']",
    "[aria-label*='\u0432\u0432\u0435\u0434\u0438\u0442\u0435']",
    "[placeholder*='消息']",
    "[aria-label*='消息']",
    ".ww-editor [contenteditable='true']",
    "[class*='editor'] [contenteditable='true']",
    "[class*='input'] [contenteditable='true']",
    "[class*='input'] textarea",
    "[class*='editor'] textarea",
    "[class*='textarea']",
    "[class*='TextArea']",
    "[class*='composer'] [contenteditable='true']",
    "[class*='sendbox'] [contenteditable='true']",
    "[class*='Editor'] [contenteditable='true']",
    "[class*='Input'] [contenteditable='true']",
    "[class*='Textarea'] [contenteditable='true']",
    "[class*='Composer'] [contenteditable='true']",
    "[class*='SendBox'] [contenteditable='true']",
    "xpath=//*[contains(normalize-space(.), '\u8bf7\u8f93\u5165\u6d88\u606f') or contains(normalize-space(.), '\u8bf7\u8f93\u5165') or contains(normalize-space(.), '\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430') or contains(normalize-space(.), '\u0432\u0432\u0435\u0434\u0438\u0442\u0435 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435')]/ancestor-or-self::*[self::textarea or @contenteditable='true' or @contenteditable='plaintext-only' or @role='textbox' or contains(@class, 'input') or contains(@class, 'Input') or contains(@class, 'editor') or contains(@class, 'Editor') or contains(@class, 'textarea') or contains(@class, 'TextArea') or contains(@class, 'Textarea') or contains(@class, 'composer') or contains(@class, 'Composer') or contains(@class, 'sendbox') or contains(@class, 'SendBox')][1]",
    "xpath=//*[contains(normalize-space(.), '请输入消息') or contains(normalize-space(.), '请输入') or contains(normalize-space(.), 'Пожалуйста')]/ancestor-or-self::*[self::textarea or @contenteditable='true' or @role='textbox' or contains(@class, 'input') or contains(@class, 'editor') or contains(@class, 'textarea') or contains(@class, 'TextArea') or contains(@class, 'composer') or contains(@class, 'sendbox')][1]",
)

CHAT_SEND_BUTTON_SELECTORS = (
    "button:has-text('\u53d1\u9001')",
    "button:has-text('\u53d1\u9001\u6d88\u606f')",
    "button:has-text('\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c')",
    "[role='button']:has-text('\u53d1\u9001')",
    "[role='button']:has-text('\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c')",
    "[aria-label*='\u53d1\u9001']",
    "[aria-label*='\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c']",
    "[title*='\u53d1\u9001']",
    "[title*='\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c']",
    "xpath=//*[self::button or @role='button' or contains(@class, 'send') or contains(@class, 'Send') or contains(@class, 'submit')][(contains(normalize-space(.), '\u53d1\u9001') or contains(normalize-space(.), 'Send') or contains(normalize-space(.), '\u041e\u0442\u043f\u0440\u0430\u0432')) and not(contains(normalize-space(.), '\u94fe\u63a5')) and not(contains(normalize-space(.), '\u0441\u0441\u044b\u043b')) and not(contains(normalize-space(.), 'link'))]",
    "button:has-text('发送')",
    "button:has-text('发送消息')",
    "button:has-text('Send')",
    "button:has-text('Отправить')",
    "[role='button']:has-text('发送')",
    "[aria-label*='发送']",
    "[title*='发送']",
    "xpath=//*[self::button or @role='button' or contains(@class, 'send') or contains(@class, 'Send') or contains(@class, 'submit')][contains(normalize-space(.), '发送') or contains(normalize-space(.), 'Send') or contains(normalize-space(.), 'Отправ')]",
    ".send-btn",
    "[class*='send']",
    "[class*='Send']",
)

CHAT_ENTRY_SELECTORS = (
    "a:has-text('联系供应商')",
    "a:has-text('联系客服')",
    "button:has-text('联系供应商')",
    "button:has-text('联系客服')",
    "a:has-text('联系供应商')",
    "a:has-text('联系客服')",
    "button:has-text('联系供应商')",
    "button:has-text('联系客服')",
    "[class*='contact']",
)

# AliWangWang chat button on 1688 product pages.
# Clicking one of these typically opens a NEW browser tab with the IM chat.
CHAT_BUTTON_SELECTORS = (
    'a[trace="ww"]',
    ".offerdetail_ww_gif",
    "a:has-text('客服')",
    ".contact-wangwang",
    "a:has-text('旺旺')",
    # Broader fallbacks
    "a:has-text('联系供应商')",
    "a:has-text('联系客服')",
    "[class*='wangwang']",
    "[class*='ww-icon']",
)

# Selectors for captcha / login blockers specific to the product page.
CAPTCHA_BLOCKER_SELECTORS = (
    "#baxia-dialog-content",
    ".baxia-dialog",
    'iframe[src*="login.1688.com"]',
    ".nc-container",
)


# Read-only diagnostics selectors for /supplier_browser_test.
# TODO: Verify these selectors in logged-in product and chat pages before using
# them for any future automation flow.
IFRAME_SELECTORS = ("iframe",)

INPUT_LIKE_SELECTORS = (
    "input",
    "select",
    "[role='textbox']",
    "[role='combobox']",
    "[aria-autocomplete]",
)

TEXTAREA_SELECTORS = ("textarea",)

BUTTON_LIKE_SELECTORS = (
    "button",
    "[role='button']",
    "input[type='button']",
    "input[type='submit']",
    "a[class*='button']",
    "[class*='btn']",
    "[class*='Button']",
)

CONTENTEDITABLE_SELECTORS = (
    "[contenteditable='true']",
    "[contenteditable='plaintext-only']",
)

POSSIBLE_CHAT_MESSAGE_SELECTORS = CHAT_MESSAGE_SELECTORS + (
    "[class*='chat']",
    "[class*='Chat']",
    "[class*='dialog']",
    "[class*='conversation']",
    "[class*='bubble']",
    "[class*='ww']",
    "[class*='im']",
)

LOGIN_PAGE_SELECTORS = (
    "input[type='password']",
    "[class*='login']",
    "[id*='login']",
    "iframe[src*='login']",
)

CAPTCHA_PAGE_SELECTORS = (
    "[class*='captcha']",
    "[id*='captcha']",
    "iframe[src*='captcha']",
    ".nc-container",
    "[class*='verify']",
    "[id*='verify']",
    "[class*='checkpoint']",
)

PRODUCT_PAGE_SELECTORS = (
    "[class*='offer']",
    "[class*='detail']",
    "[class*='product']",
    "[class*='price']",
    "[class*='sku']",
)

CHAT_PAGE_SELECTORS = POSSIBLE_CHAT_MESSAGE_SELECTORS + CHAT_INPUT_SELECTORS

LOGIN_TEXT_HINTS = (
    "login",
    "sign in",
    "登录",
    "登入",
    "请登录",
    "会员登录",
    "账号登录",
    "登录",
    "登入",
    "请登录",
    "会员登录",
    "账号登录",
)

CAPTCHA_TEXT_HINTS = (
    "captcha",
    "check",
    "verify",
    "verification",
    "checkpoint",
    "验证",
    "滑块",
    "拖动",
    "alibaba group verification page",
    "亲，请拖动下方滑块完成验证",
    "验证失败",
    "验证码",
    "滑块",
    "安全验证",
    "请完成验证",
)

PRODUCT_URL_HINTS = (
    "/offer/",
    "detail.1688.com",
)

SEARCH_URL_HINTS = (
    "s.1688.com",
    "/page/offerlist",
    "keywords=",
)

CHAT_URL_HINTS = (
    "wangwang",
    "chat",
    "im.",
    "amos",
)

PRODUCT_TEXT_HINTS = (
    "商品",
    "价格",
    "起批",
    "采购",
    "供应商",
    "商品",
    "价格",
    "起批",
    "采购",
    "供应商",
)

CHAT_TEXT_HINTS = (
    "旺旺",
    "聊天",
    "消息",
    "发消息",
    "发送",
    "联系供应商",
    "旺旺",
    "聊天",
    "消息",
    "发消息",
    "发送",
    "联系供应商",
)
