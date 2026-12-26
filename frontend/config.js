// Backend origin for the API when the frontend is hosted separately (e.g. Vercel).
// Local runs (`python run.py`) ignore this and always use the same origin.
// The Render service (https://universal-media-extractor-api.onrender.com) is
// blocked by YouTube's datacenter bot check, so it points at the tunnel that
// fronts the local backend for now. start-public.bat rewrites this on restart.
window.UME_API_BASE = "https://defensive-ray-vids-activities.trycloudflare.com";
