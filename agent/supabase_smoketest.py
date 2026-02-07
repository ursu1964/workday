from dotenv import load_dotenv
import os
from supabase import create_client

load_dotenv()
print("Running Supabase smoke test...")

url = os.getenv("SUPABASE_URL")
anon = os.getenv("SUPABASE_ANON_KEY")
email = os.getenv("SUPABASE_EMAIL")
password = os.getenv("SUPABASE_PASSWORD")

if not all([url, anon, email, password]):
    raise SystemExit("Missing Supabase env vars")

client = create_client(url, anon)
res = client.auth.sign_in_with_password({"email": email, "password": password})
uid = res.user.id
print("Logged in:", uid)

client.table("sessions").insert({"user_id": uid}).execute()
client.table("messages").insert({"user_id": uid, "role": "user", "content": "smoke test"}).execute()

rpc = client.rpc("search_user_messages", {
    "search_query": "smoke",
    "user_uuid": uid,
    "max_results": 5
}).execute()

print("RPC rows:", len(rpc.data or []))
print("All checks passed")
