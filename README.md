# HelpHub (college project prototype)

A roadside / local-help web app. A **User** asks for help (category, description, photo, location),
a **Helper** (another account) sees the request and offers to help. The user chooses a helper (for paid work after approving a price) and the helper updates the progress.
**HelpHub itself is free:** no platform fees, commissions, subscriptions or payments to HelpHub.
Includes SMS-OTP login, camera photo upload, readable location, history, ratings and an AI assistant.

> College prototype, not real emergency infrastructure. In a real emergency call **112**.

```
Frontend  : GitHub Pages            (index.html, config.js, chatbot.css, chatbot.js)
Backend   : Flask on Render         (app.py, marketplace.py, chat.py)
Database  : Postgres in the cloud   (Neon)   -- or a local SQLite file while testing
SMS       : MSG91 or Twilio         (real OTP text messages)
AI        : any OpenAI-compatible service, or Anthropic   (chatbot)
```

## Folder structure

```
HELPHUB/                      <- your GitHub repo (GitHub Pages serves this folder)
├── index.html                the whole app UI (edited)
├── config.js                 NEW  public setting: API_BASE_URL (your backend address)
├── chatbot.css               NEW  chat widget look
├── chatbot.js                NEW  chat widget logic
├── app.py                    backend: OTP login, requests, photo, address lookup (edited)
├── marketplace.py            NEW  backend: offers, prices, chat, notifications, reports, payment reports
├── chat.py                   backend: POST /api/chat (AI assistant)
├── requirements.txt          Python packages
├── .env.example              NEW  list of settings (copy to .env locally)
├── .gitignore                keeps .env and database files out of GitHub
└── README.md
```
`.env` (your real secrets, local only) and `database.db` are created by you/the app and are **never** committed.

## Settings (environment variables) - where each one goes

Locally: copy `.env.example` to `.env` next to `app.py` and fill it in.
On Render: Dashboard -> your service -> **Environment** -> add each variable.
**Never** put any of these in `index.html`, `config.js` or GitHub.

| Variable | Needed for | Example / notes |
|---|---|---|
| `OTP_SECRET` | OTP login (required) | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `DATABASE_URL` | cloud database | Neon connection string. Empty = local SQLite file |
| `SMS_PROVIDER` | OTP SMS | `msg91` or `twilio` |
| `SMS_API_KEY` | OTP SMS | MSG91 Auth Key, or Twilio Account SID |
| `SMS_API_SECRET` | Twilio only | Twilio Auth Token |
| `SMS_TEMPLATE_ID` | MSG91 only | your approved OTP template id |
| `SMS_FROM` | Twilio only | Twilio number `+1...` or Messaging Service SID `MG...` |
| `HELPHUB_ALLOWED_ORIGINS` | CORS | `https://abhisheksingh800512.github.io` (already the default) |
| `TRUST_PROXY` | on Render | `1` |
| `AI_PROVIDER` / `AI_API_KEY` / `AI_MODEL` / `AI_BASE_URL` | chatbot | see "AI chatbot" below |
| `GEOCODER_USER_AGENT` | address lookup | `HelpHub-College-Project/1.0 (you@example.com)` |
| `ROUTING_URL` | ETA (optional) | empty = free OSRM demo server (no key, no live traffic) |
| `FIREBASE_PROJECT_ID` | Firebase login (optional) | your Firebase project id (public, not a secret) |
| `OFFER_RADIUS_KM` | helpers (optional) | how far a request may be from a helper who shares their position (default 50) |

`API_BASE_URL` (the backend address) is **not** a secret, so it lives in `config.js`.

## Run on your computer

```
pip install -r requirements.txt
copy .env.example .env        (Windows)     cp .env.example .env   (Mac/Linux)
# edit .env: set OTP_SECRET and your SMS settings
python app.py
```
Open **http://127.0.0.1:5000**. The login screen should say *Server connected*.
With `DATABASE_URL` empty a file `database.db` is created automatically.
Do not double-click `index.html` (the backend only accepts calls from known websites).

## Database (cloud) - Neon Postgres, free

1. neon.tech -> create a project -> copy the **connection string** (starts with `postgresql://`).
2. Put it into `DATABASE_URL` (Render environment). Tables are created automatically on the first start.
3. Old accounts from the password version are kept in a table called `users_old_password_accounts`; everyone signs up again with a mobile number.

Tables: `users` (id, full_name, email, phone_number, phone_verified, role, created_at, updated_at, avatar - unique phone and unique email),
`otp_codes` (hashed codes only), `otp_requests` (rate limiting), `pending_signups`, `sessions` (hashed tokens), `requests`,
`helper_locations` (the helper's latest shared position, one row per request, deleted when the job ends) and `request_declines`.
Everything is created / upgraded automatically on start; nothing is deleted.

## SMS provider setup (real OTP)

**Option A - MSG91 (made for India).**
1. Create an account at msg91.com and complete KYC.
2. India requires **DLT registration**: register your entity and an OTP template (Jio/Airtel/Vi DLT portal). Create the same template in MSG91 (it contains `##OTP##`) and copy its **Template ID**.
3. MSG91 -> API/Authkey: copy the **Auth Key**. Also check **IP security / whitelisting**: Render's outgoing IP changes, so turn IP whitelisting **off** for this key (or SMS will be rejected).
4. Set `SMS_PROVIDER=msg91`, `SMS_API_KEY=<Auth Key>`, `SMS_TEMPLATE_ID=<Template ID>`.
5. New MSG91 accounts may be in demo/trial mode until KYC and DLT are approved.

**Option B - Twilio (fastest for a demo).**
1. twilio.com -> trial account -> get a phone number.
2. On the trial account SMS can only go to numbers you **verify** in the Twilio console (Verified Caller IDs) - verify your own number and your teacher's.
3. Set `SMS_PROVIDER=twilio`, `SMS_API_KEY=<Account SID>`, `SMS_API_SECRET=<Auth Token>`, `SMS_FROM=<your Twilio number>`.
4. Sending to Indian numbers outside trial also needs DLT registration.

There is no fake mode: if SMS is not configured, "Send OTP" says SMS isn't set up. The OTP is created with Python's `secrets`, saved only as an HMAC hash, valid 5 minutes, one use, 5 wrong tries, 60-second resend gap, max 5 SMS per number per hour (10 per day) and 20 per IP per hour.

## Login: what it does, and what to check when it doesn't work

**Flow:** mobile number (+91) -> *Send OTP* -> enter the 6-digit OTP -> HelpHub opens the **User** dashboard (Home) or the **Helper** dashboard, depending on the account type chosen at sign-up. *Logout* is in Profile (users) and the top-right icon (helpers). The login survives a page refresh, but **a saved login is only trusted after the server confirms it**: while it is checked you see "Checking your login...", and if the server says no (or can't be reached) you stay on the login screen with a message and a *Try again* / *Log in with a different number* button.

**Why the login screen could be "missing" (what was found and fixed):** a visitor whose browser still held an old saved login skipped the login screen straight to the dashboard whenever the server could not confirm it (server not reachable, `config.js` missing or still a placeholder, or an old deployment). Now the dashboard is never shown until the server confirms the login.

| What you see | Cause | Fix |
|---|---|---|
| "Checking your login..." then "Unable to connect to HelpHub server." | backend not running / wrong address / Render service asleep | open `https://YOUR-BACKEND/api/health`; wait ~1 minute on Render free and press **Try again** |
| "The app isn't connected to a server yet..." | `config.js` not uploaded, or `API_BASE_URL` still `YOUR-BACKEND...` | set `API_BASE_URL` in `config.js`, **or** in `INLINE_API_BASE_URL` at the top of the script in `index.html` (single-file setup) |
| "Server connected, but SMS / OTP isn't set up..." | `OTP_SECRET` or the SMS provider variables are missing on the backend | add them in the host's Environment page (see "SMS provider setup") |
| "We couldn't send the SMS right now" | provider rejected the request (wrong key, DLT template not approved, Twilio trial number not verified) | check the backend log line `SMS to +91 98XXXXX... failed: ...` |
| Console says *blocked by CORS policy* | your site's address is not allowed by the backend | add it to `HELPHUB_ALLOWED_ORIGINS` |
| Requests fail on https://...github.io | `API_BASE_URL` starts with `http://` | use the `https://` address |
| Old login keeps coming back | browser still has `helphub.session` | now handled; or press *Log in with a different number* |

## Login with Firebase (optional alternative to the SMS provider)

Use this if you do not want to deal with MSG91 / DLT. Firebase sends the SMS; HelpHub's backend then **verifies Firebase's signed proof** (Google's public keys, your project id, freshness, one-time use) before it creates the account or the session. The OTP itself is never seen or checked by HelpHub's own code, and a wrong or forged proof is refused.

1. console.firebase.google.com -> **Add project**.
2. **Project settings -> Your apps -> Web (</>)** -> register the app -> copy the config (`apiKey`, `authDomain`, `projectId`, `appId`). The `apiKey` here is a public identifier, not a secret (access is controlled by *Authorized domains* below).
3. **Build -> Authentication -> Get started -> Sign-in method -> Phone -> Enable -> Save.**
4. **Authentication -> Settings -> Authorized domains -> Add domain**: `abhisheksingh800512.github.io` (and `localhost` for local testing; open the app at `http://localhost:5000`, not `127.0.0.1`).
5. **Billing:** according to Firebase's current documentation, sending real SMS needs the **Blaze (pay-as-you-go)** plan. Upgrade in the console, set a budget alert, and consider restricting SMS to India if the console offers an *SMS region policy*. Google also limits sends per IP and per day.
6. **Free testing without SMS:** Phone sign-in method -> **Phone numbers for testing**: add a fictional Indian-format number (for example `+91 98111 00001`) with a code you choose. That is Firebase's own test feature (no SMS is sent); the code is checked by Firebase, not by HelpHub.
7. Backend: set the environment variable `FIREBASE_PROJECT_ID=your-project-id` (no key or secret) and make sure `PyJWT[crypto]` is installed (`pip install -r requirements.txt`).
8. `config.js`: set `AUTH_PROVIDER: "firebase"` and paste your `FIREBASE_CONFIG`.
9. Open the site: the login screen should say **Server connected**.

Not tested against a live Firebase project (no account or internet here). It was tested with a stand-in for the Firebase SDK and a locally generated signing key; run the checklist below with a Firebase test number first.

## Deploy the backend (Render)

1. Push this folder to GitHub.
2. render.com -> **New -> Web Service** -> pick the repo. Runtime **Python 3**.
3. Build command: `pip install -r requirements.txt`  Start command: `gunicorn app:app`
4. Environment: add the variables from the table above (`OTP_SECRET`, `DATABASE_URL`, SMS values, `TRUST_PROXY=1`, AI values).
5. Deploy. Open `https://YOUR-SERVICE.onrender.com/api/health` - you should see `{"ok": true, "smsConfigured": true, ...}`.
6. Free Render services sleep after inactivity: the first request after a pause can take about a minute.

## Connect GitHub Pages to the backend

1. Open `config.js` and set `API_BASE_URL: "https://YOUR-SERVICE.onrender.com"` (https, no trailing slash).
2. Commit and push. GitHub Pages updates in about a minute.
3. Open `https://abhisheksingh800512.github.io/HELPHUB/` - the login screen shows **Server connected**.
4. If your Pages address differs, add it to `HELPHUB_ALLOWED_ORIGINS` on Render.

## AI chatbot ("HelpHub AI")

Browser -> `POST /api/chat` on your backend -> AI service -> answer. Only logged-in users can use it. The key stays on the server.
Pick one service and set the variables on Render / in `.env`:

| Service | AI_PROVIDER | AI_BASE_URL | AI_MODEL |
|---|---|---|---|
| OpenAI | `openai` | (leave empty) | model name from OpenAI docs |
| Google Gemini (has a free tier) | `openai` | `https://generativelanguage.googleapis.com/v1beta/openai` | model name from Google AI docs |
| Groq | `openai` | `https://api.groq.com/openai/v1` | model name from Groq docs |
| Anthropic Claude | `anthropic` | (leave empty) | model name from Anthropic docs |

Model names change over time - copy the current one from the provider's documentation.
Privacy: only the typed chat text is sent (emails, phone numbers, OTP-like codes and key-like strings are masked first). No account, request or location data is added. If the AI is down the user sees *"Sorry, abhi AI Assistant available nahi hai. Thodi der baad try karein."* and, for emergency words, a "Call 112" banner. Limit: 20 messages per user per 10 minutes.

## Free and paid help: how a request works

Two service types: **Free community help** (never needs payment) and **Paid professional service** (plumbing, electrical work, repairs...). Choosing Plumbing / Electrical Work / Repair Service switches the form to Paid (you can change it).

1. The user posts a request (category, description, optional photo, location, type of help).
2. Eligible helpers (category matches their profile services; within `OFFER_RADIUS_KM` when they share their position) see it, nearest first, and tap **Accept Request**. This only **shows interest** (an "offer"). It does not assign the helper and, for paid work, it is **not** an agreement to pay.
3. **Paid:** the interested helper proposes a price in INR, with an optional labour / material breakdown (must add up) and a note. The user sees all proposals, cheapest first, with each helper's rating, review count, completed jobs and distance, and can chat with each helper first.
4. **Free:** the user taps **Choose this helper**. **Paid:** the user taps **Accept Price** (the exact amount they saw; if the helper changed it meanwhile the server refuses and asks them to look again) or **Reject & Find Another Helper** (no penalty; the request stays open for other helpers).
5. Only now the request is **Confirmed**: the helper is assigned, the agreed price is saved, other helpers are told, and contact details become available.
6. The agreed price is **locked**. If extra work or material is needed the helper sends a **price change request** with a reason; the price changes only if the user approves it.
7. After completion the user can rate the helper once (1-5 stars + optional review). Ratings, review counts and completed jobs are calculated from stored data; nothing is made up.

Statuses people see: **Requested, Helper Interested, Price Proposed (paid only), Confirmed, On the Way, Arrived, Completed, Cancelled.** (Database words: `Searching for help`, `Helper Found`, `On The Way`, `Arrived`, `Completed`, `Cancelled`; the offer states live in the `offers` table.)

**Chat:** one conversation per (request, helper), before and after confirmation, until the request is completed or cancelled (then it is read-only). Only the requester and that helper can read or send; every call is checked on the server. Messages show the sender's name and time, unread counts appear on the Chat buttons, and the page polls every few seconds (no websockets or push). Phone numbers are never shown automatically before confirmation.

**Payments:** arranged directly between the people (cash or UPI) **outside HelpHub**. HelpHub has no payment gateway, never asks for UPI PINs, card details or OTPs, and **does not verify payments**. After a paid job each person can only *report* "paid" / "received"; those reports are stored separately from the agreed price and are labelled "not verified by HelpHub".

**Indicative price range:** shown only if a real row exists in the `price_guides` table (category, optional city, min/max INR, source). The table is **empty by default** and HelpHub never invents prices. If you have a reliable source, add rows yourself, for example:
`INSERT INTO price_guides (category, city, min_inr, max_inr, source, updated_at) VALUES ('Plumbing', 'Ghaziabad', 300, 900, 'Your source here', '2026-10-01');`
It is labelled "Indicative estimate only, not a guaranteed market rate", and helpers are never labelled as overcharging because of it.

**Reports:** from a chat or helper card either person can report the other (harassment, pressure/unsafe behaviour, fraud, other). Reports are saved in the `reports` table (one per reporter, person and request). There is no admin screen in this prototype: review them with SQL (`SELECT * FROM reports;`).

**Notifications:** real in-app notifications in the bell menu (new requests for matching helpers, helper interest, price proposed / accepted / rejected, price change requests and decisions, confirmed / not selected, cancellations, On the Way / Arrived / Completed). They are created by the server and shown while the app is open. **No push, SMS or email notifications are sent.**

New API routes (all need login; roles and ownership are checked on the server): `POST /api/requests/<id>/offers`, `GET /api/requests/<id>/offers`, `GET /api/offers/mine`, `PUT /api/requests/<id>/offers/<oid>/price`, `POST .../offers/<oid>/choose | accept-price | reject`, `POST /api/requests/<id>/price-revision`, `PUT .../price-revision/<rid>`, `GET|POST /api/requests/<id>/chat`, `GET /api/notifications`, `POST /api/notifications/read`, `GET /api/notifications/summary`, `POST /api/reports`, `PUT /api/requests/<id>/payment-report`, `GET /api/helpers/<id>/profile`, `GET /api/helpers/<id>/photo`, `GET|PUT /api/profile/services`. The old one-click `PUT /api/requests/<id>/accept` was replaced by offers.

Database changes (applied automatically, nothing deleted): new columns on `requests` (`service_type`, `agreed_price_inr`, `price_agreed_at`, `city`, `completed_at`, `payment_user_reported_at`, `payment_helper_reported_at`) and `users.services`; new tables `offers`, `messages`, `price_revisions`, `notifications`, `reports`, `price_guides`. Old requests become `free`.

## Accepted request: contact, live location, ETA, ratings

Status flow after confirmation: **Confirmed -> On the Way -> Arrived -> Completed** (or Cancelled). In the database these are
`Searching for help`, `Helper Found`, `On The Way`, `Arrived`, `Completed`, `Cancelled` (`Help Started` only exists in old requests).
The helper moves the job forward; the requester can cancel, or confirm Completed once the helper has arrived.

- **Contact:** after the requester confirms a helper, `GET /api/requests/<id>/contact` gives each of the two people the *other* person's name, **OTP-verified** phone number, optional profile photo and (for the helper) rating. Nobody else can call it, it answers 403 before confirmation and after the request ends, and phone numbers are never in lists or the open-requests list. The Call button is a `tel:` link. The number stored on a request is always the account's verified number, never one typed in the browser.
- **Live location (helper):** on an active job the helper taps **Share my live location**, confirms, and allows the browser permission. While the page stays open the position is sent about every 15 seconds (`PUT /api/requests/<id>/helper-location`). **Stop Sharing Location** deletes it immediately. Completing or cancelling the job also deletes it, and logging out stops sharing. Only the requester and that helper can read it.
- **Distance and ETA:** the requester sees the helper's readable place name (OpenStreetMap Nominatim), the straight-line distance (clearly labelled as straight line) and an ETA from a **road routing service** (OSRM demo server, no key). The ETA is never calculated from the straight-line distance. If the routing service cannot answer the screen says "ETA unavailable". The ETA does **not** include live traffic.
- **Map:** [Leaflet](https://leafletjs.com) with OpenStreetMap tiles, loaded from `unpkg.com` in `index.html` (no key). If that script is blocked, a Google Maps link is shown instead.
- **Ratings:** `GET .../contact` returns the helper's average and count from the real stored reviews ("New helper - no ratings yet" when there are none). Only the requester of a Completed request can rate once.
- **Decline:** a helper can decline an open request; it disappears for them only.
- **Profile photo:** optional, uploaded from Profile (resized to 256 px), shown to the other person on an accepted request.

Limits to know: this is a web page, so live location only updates while the helper keeps the page open in the foreground (phones pause browsers in the background). It is not push-notification or background tracking. OSRM's public server is for light use; the ETA is a typical-speed estimate.

## Photo (camera) and location

- **Take Photo** uses `<input type="file" accept="image/*" capture="environment">`: phone browsers open the **rear camera directly**. **Choose from Gallery** is a normal picker. Desktops ignore `capture` and show the file picker. After picking: preview -> **Retake** / **Use Photo**. The image is shrunk to max 1280 px and saved as a JPEG with the request; only the requester and the helper who accepted it can fetch it (`GET /api/requests/<id>/photo`).
- **Readable location**: the browser gives latitude/longitude; our server (`GET /api/geocode/reverse`) asks OpenStreetMap **Nominatim** (no API key) and returns e.g. *Raj Nagar, Ghaziabad, Uttar Pradesh, India*. Coordinates are kept internally (for the map link) but not shown. Nominatim is a free public service with a 1 request/second policy; the server caches results and rate-limits each user. For heavy use switch to a paid geocoder and keep its key in an environment variable.

## Test checklist

0. Login: open the site in a private window -> you must see the login screen with the **+91** mobile field. Sign up as a User and as a Helper (two windows): each opens its own dashboard; refresh keeps you logged in; Logout returns to the login screen; log in again with OTP.
1. `/api/health` shows `ok`, `smsConfigured: true`, `otpSecretSet: true` (or `firebaseConfigured: true` when using Firebase).
2. Sign Up (name, email, mobile) -> an SMS arrives -> enter OTP -> Home. Check the Neon table `users`.
3. Wrong OTP -> "Wrong OTP. You have N attempts left." 5 wrong -> "Too many wrong attempts". Wait 5 min -> "expired".
4. Resend is disabled for 60 s, then works; the old code stops working.
5. Log out, Log in with the same mobile number + OTP. An unknown number says "No account found".
6. Same mobile or same email again at Sign Up -> "already registered".
7. Accounts: one User and two or three Helpers (private windows). **Free:** User posts a Flat Tyre request; two helpers press Accept Request; the user chats with both, then taps Choose this helper. **Paid:** user posts Plumbing; helpers propose prices; compare; Reject one; Accept Price on another; helper requests a price change and the user approves it; complete; report payment; rate. For the confirmed helper check the contact card (name, verified number, Call), tap **Share my live location** on the helper side and watch the map, distance and ETA on the user side; **Stop Sharing**; On the Way -> Arrived -> Completed; User rates; sharing stops by itself.
8. Phone: open the **GitHub Pages https** address on your phone -> Request screen -> **Take Photo** opens the camera -> Use Photo -> Request help. (Location needs https; `http://192.168...` addresses are blocked by phone browsers.)
9. Location: **Use My Current Location** shows "Getting your location..." then the address; deny permission to see "Location permission is required to find nearby help."
10. AI: tap the **AI** button -> "Meri bike kharab ho gayi" -> answer points to Request Help; "Emergency hai" shows the Call 112 banner.

8. Chat permissions: a helper who never offered, or a different user, must not be able to open the chat (the server answers 404).
9. Unauthorized price actions: a requester cannot propose a price and a helper cannot accept one (403); a stale price cannot be accepted (409).
10. Reviews: rating is only possible after Completed and only once; the helper profile average is computed from stored reviews.
11. Location failure / camera denied: block location or the camera and confirm the exact messages and the typed-address / gallery fallbacks.

## Security notes (prototype level)

- No secrets in frontend files; passwords are not used. OTPs and session tokens are stored hashed.
- Sessions are random bearer tokens kept in the browser (localStorage, 7 days) - a safer long-term setup is an HttpOnly cookie, which needs the frontend and backend on the same registrable domain (cross-site cookies are blocked by Safari/Firefox, so it is not used with github.io + onrender.com).
- Email is collected but not verified; only the mobile number is verified.
- Only the requester and the confirmed helper can see contact details, live location and (with interested helpers) the request photo; chat, prices and reviews are checked per request on the server.
- HelpHub does not hold money: there is no payment gateway, no stored UPI/card data, and no payment is ever marked verified.
- Not production-grade emergency infrastructure.

## Future scope

Email verification, helper identity checks, live helper tracking, push notifications, nearby-distance matching, payments, admin panel, real emergency-service integration, Google Maps API routing, HttpOnly-cookie sessions on a custom domain.
