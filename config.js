// HelpHub front-end settings  (this file is public - it is downloaded by every visitor)
//
// API_BASE_URL = the web address of your deployed HelpHub BACKEND.
//   Example:  "https://helphub-api.onrender.com"      (no "/" at the end, must start with https://)
//
// NEVER put passwords, API keys or SMS credentials in this file. Those belong ONLY in the
// backend's environment variables (see .env.example).
//
// When you open the site on your own computer at http://127.0.0.1:5000 this value is ignored.
window.HELPHUB_CONFIG = {
  API_BASE_URL: "https://YOUR-BACKEND.onrender.com",

  // How OTPs are sent:  "sms" (default: your backend + MSG91/Twilio)   or   "firebase" (Firebase Phone Authentication)
  AUTH_PROVIDER: "sms"
  // If AUTH_PROVIDER is "firebase", paste your Firebase WEB settings here (Firebase console > Project settings > Your apps).
  // These values are public identifiers, not secrets, but only add them for a project you control.
  // , FIREBASE_CONFIG: { apiKey: "...", authDomain: "YOUR-PROJECT.firebaseapp.com", projectId: "YOUR-PROJECT", appId: "..." }
  // Optional: seconds before "Resend OTP" works when using Firebase (default 60)
  // , RESEND_SECONDS: 60
  // Optional: how often a helper's live location is sent, in milliseconds (default 15000, minimum 5000).
  // , SHARE_INTERVAL_MS: 15000
};
