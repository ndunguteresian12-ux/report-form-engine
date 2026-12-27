"""Terms and Conditions (/terms) and Privacy Policy (/privacy)."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()
UPDATED = "27 December 2026"
CONTACT = 'Contact us at <a href="mailto:support@elimuhub.net">support@elimuhub.net</a>, 0728 850 004 or 0756 831 022.'

TERMS = [
 ("1. Who these terms are between", ["Elimu Hub is a school management platform provided by CoreDesk Technologies (\"we\"). These terms apply to the school that registers (\"the School\") and the people it authorises. The person registering confirms they have authority to accept them for the School."]),
 ("2. The service", ["The platform supports learner and staff records, marks and reports, timetables, schemes of work, fee records, SMS messages and a learner portal. We may add, change or withdraw features, and will give reasonable notice before withdrawing one that schools substantially rely on."]),
 ("3. Accounts", ["New school accounts may be reviewed before activation. The School decides who gets access and must remove it when a person leaves. Users must keep passwords private and report suspected misuse promptly."]),
 ("4. School responsibilities", ["The School is responsible for the accuracy of what it enters, for having a lawful basis to collect it (including parent or guardian consent where required for children), and for telling learners, parents and staff how their data is used. The School must check reports, fee balances and other outputs before relying on or issuing them."]),
 ("5. Acceptable use", ["Users must not access data they are not authorised to see, attempt to break or overload the platform, upload unlawful or harmful content, send unsolicited or abusive messages, or resell access without our written agreement."]),
 ("6. Fees and payment", ["Prices are those shown in the platform or agreed in writing. We will give at least 30 days' notice of a price change, which applies from the next billing period. Teachers may pay individually for scheme of work downloads.",
   "When a subscription is unpaid, administrators cannot print or download, and teachers cannot enter marks, open reports and analysis, or print outside schemes of work. The learner portal remains available.",
   "Fees are not refundable except where the law requires it or where we charged in error. SMS credit is used when a message is submitted for sending; delivery depends on mobile networks and providers."]),
 ("7. Ownership", ["The School's records remain the School's. We own the platform, its software and design. We use School data only to provide, secure and support the service, or as the law requires."]),
 ("8. Availability", ["We take reasonable care to keep the platform available and secure, but do not guarantee uninterrupted or error-free service. Outages may arise from maintenance, internet or power failures, or third-party providers. The School should keep its own copies of important reports."]),
 ("9. Liability", ["To the extent the law allows, we are not liable for indirect or consequential loss, lost profit, or loss caused by inaccurate data entered by users, shared passwords or events outside our reasonable control. Our total liability in any 12 months is limited to the fees the School paid us in that period. Nothing here limits liability that cannot lawfully be limited, including duties under data protection law."]),
 ("10. Ending the agreement", ["Either party may end it with 30 days' written notice. We may suspend access for serious or repeated breach, non-payment or a security risk, with notice where practical. For 90 days after termination the School may request an export of its records, even if fees are owed. We then delete them, except where the law requires us to keep them; backup copies expire on their normal cycle."]),
 ("11. Changes and disputes", ["We will give at least 30 days' notice of material changes, and a School that does not agree may end the agreement before they take effect. Kenyan law applies. The parties will first try to resolve a dispute by discussion for 30 days, after which either may go to the Kenyan courts.", CONTACT]),
]

PRIVACY = [
 ("1. Our roles", ["For learner, parent and staff records, the School is the data controller and CoreDesk Technologies is the data processor, acting on the School's instructions under the Data Protection Act, 2019. For school registration, billing and our own security records, CoreDesk Technologies is the data controller."]),
 ("2. Data we handle", ["Learners: names, admission number, class, stream, marks, reports and fee records. Parents and guardians: phone numbers and messages sent to them.",
   "Staff: name, email, phone number, TSC number, role and teaching assignments. Schools: name, location, logo, contacts, subscription and payment records.",
   "All users: login and activity records, IP address and technical logs. We do not collect fingerprints or other biometric data."]),
 ("3. Why we use it", ["We use data to run school administration and reporting, give users access, send school messages, process payments, provide support and protect the platform. We do not sell personal data or use learner data for advertising."]),
 ("4. Children", ["Schools must obtain parent or guardian consent where the law requires it and process children's data in the child's best interests. Parents and guardians can ask the School to see or correct their child's records."]),
 ("5. Who receives data", ["Authorised users at the same School, according to their role; our service providers for hosting, database, backups, email, SMS and payments (including Safaricom M-Pesa, Paystack and Equity Jenga); and authorities where the law requires it."]),
 ("6. Storage outside Kenya", ["Some service providers store or process data outside Kenya. Such transfers must meet the safeguards required by the Data Protection Act."]),
 ("7. Security", ["We use measures such as encrypted connections, hashed passwords, role-based access and limits on repeated login attempts. No system is completely secure. If we become aware of a personal data breach affecting a School's records, we will notify the School within 48 hours and help it meet its own duties."]),
 ("8. How long we keep data", ["School records are kept while the account is active and then handled as described in section 10 of the Terms. Payment, accounting and security records are kept as long as the law or the security of the platform requires."]),
 ("9. Your rights", ["You may ask how your data is used, to access or correct it, to object to processing, and to have false or unnecessary data deleted. For school records, ask the School first; we will help it respond. You may also complain to the Office of the Data Protection Commissioner."]),
 ("10. Cookies and device storage", ["We use essential cookies to keep you signed in and secure. Your browser may also store your display preference and, for up to 7 days, unsaved mark drafts. On a shared computer, save or discard drafts and log out."]),
 ("11. Changes and contact", ["We will post changes on this page and tell Schools about material ones.", CONTACT]),
]


def _page(title, sections):
    body = "".join(f"<h2>{h}</h2>" + "".join(f"<p>{p}</p>" for p in ps) for h, ps in sections)
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>Elimu Hub | {title}</title><style>
    body{{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:720px;margin:0 auto;padding:28px 20px 60px;color:#16243a;line-height:1.65}}
    h1{{font-family:Cambria,Georgia,serif;margin-bottom:4px}} h2{{font-size:18px;margin-top:28px}} a{{color:#0b6b4f}}
    </style></head><body><h1>{title}</h1><p>Last updated: {UPDATED}</p>{body}
    <p><a href="/terms">Terms and Conditions</a> · <a href="/privacy">Privacy Policy</a> · <a href="/register">Back to registration</a></p>
    </body></html>"""


@router.get("/terms", response_class=HTMLResponse)
def terms_page():
    return _page("Terms and Conditions", TERMS)


@router.get("/privacy", response_class=HTMLResponse)
def privacy_page():
    return _page("Privacy Policy", PRIVACY)
