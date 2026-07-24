"""Shared positive-evidence selectors for app and isolated browser image."""


AUTHENTICATED_ACCOUNT_SELECTORS = (
    '[data-qa="mainmenu_applicantProfile"]',
    '[data-qa="applicant-profile"]',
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
MARKER_SELECTORS = {
    "captcha": CAPTCHA_SELECTORS,
    "applicant-account": AUTHENTICATED_ACCOUNT_SELECTORS,
    "applicant-resumes": AUTHENTICATED_RESUME_SELECTORS,
}
