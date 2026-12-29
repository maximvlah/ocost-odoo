{
    "name": "Documents for Bank Payments",
    "summary": "Beside a payment nothing is booked for, its document from Ocost",
    "version": "19.0.1.2.0",
    "category": "Accounting/Accounting",
    "author": "Ocost",
    "website": "https://ocost.io",
    "license": "LGPL-3",
    "depends": ["ocost_account", "account_accountant"],
    "data": [
        "security/ir.model.access.csv",
        "data/cron.xml",
        "views/journal.xml",
    ],
    "assets": {
        "web.assets_backend": ["ocost_bank/static/src/**/*"],
        "web.assets_tests": ["ocost_bank/static/tests/tours/**/*"],
    },
    "auto_install": True,
}
