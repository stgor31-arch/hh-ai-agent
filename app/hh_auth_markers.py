"""Shared positive-evidence selectors for app and isolated browser image."""


AUTHENTICATED_ACCOUNT_SELECTORS = (
    '[data-qa="mainmenu_applicantProfile"]',
    '[data-qa="applicant-profile"]',
)
ACCOUNT_IDENTITY_ATTRIBUTES = (
    "data-hh-account-id",
    "data-account-id",
    "data-user-id",
)
AUTHENTICATED_RESUME_SELECTORS = (
    'a[data-qa="resumes-link"]',
    '[data-qa="mainmenu_myResumes"]',
)
CAPTCHA_SELECTORS = (
    '[data-qa*="captcha"]',
    '[class*="captcha"]',
    'iframe[src*="captcha"]',
    'input[name*="captcha"]',
    'text="Введите код с картинки"',
    'text="Подтвердите, что вы не робот"',
)
REAUTH_SELECTORS = (
    'form[data-qa="login-form"]',
    '[data-qa="account-login"]',
    '[data-qa="login"]',
    'input[name="username"]',
)
MARKER_SELECTORS = {
    "captcha": CAPTCHA_SELECTORS,
    "applicant-account": AUTHENTICATED_ACCOUNT_SELECTORS,
    "applicant-resumes": AUTHENTICATED_RESUME_SELECTORS,
}
