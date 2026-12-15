import json
import urllib.request
import urllib.error
import os

KEY = os.environ["DASHSCOPE_API_KEY"]
URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions"

payload = {
    "model": "qwen-plus",
    "messages": [
        {"role": "system", "content": "You write short Google Maps reviews. Output only the body."},
        {"role": "user", "content": "Business: Corner Bakery. Rating: 4 of 5. 20-40 words."},
    ],
    "temperature": 0.9,
    "max_tokens": 200,
    "stream": False,
}
req = urllib.request.Request(
    URL, data=json.dumps(payload).encode(), method="POST",
    headers={"Content-Type": "application/json", "Authorization": f"Bearer {KEY}"},
)
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode())
    print("HTTP OK")
    print("model:", data.get("model"))
    print("usage:", data.get("usage"))
    print("content:", data["choices"][0]["message"]["content"])
except urllib.error.HTTPError as e:
    print("HTTP", e.code)
    print(e.read().decode("utf-8", "replace")[:1200])
except Exception as e:
    print("ERR", type(e).__name__, e)
