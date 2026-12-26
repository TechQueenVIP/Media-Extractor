// Backend origin for the API when the frontend is hosted separately (e.g. Vercel).
// Local runs (`python run.py`) ignore this and always use the same origin.
// Render holds the YouTube cookies secret needed to pass its datacenter bot check.
// start-public.bat can temporarily point this at a local tunnel as a fallback.
window.UME_API_BASE = "https://universal-media-extractor-api.onrender.com";
