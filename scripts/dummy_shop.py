#!/usr/bin/env python3
"""A throwaway local storefront for SAFELY testing web_write.

Serves a fake shop with a "Buy Now" button and a "Post a message" form on 127.0.0.1, and
records every action to a log. Point a web_write task at it to exercise the full
plan -> approve -> execute click path with ZERO real-world effect — no money, no third party.
Run inside the app container:  python3 /app/scripts/dummy_shop.py
Check what happened:           curl -s http://127.0.0.1:8899/log
"""
from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

PORT = int(os.environ.get("DUMMY_SHOP_PORT", "8899"))
LOG = "/tmp/dummy_shop_actions.log"

# Mutable so a change-detection test can move the price between runs (GET /setprice?p=7.49).
CURRENT_PRICE = os.environ.get("DUMMY_SHOP_PRICE", "9.99")

PAGE = """<!doctype html><html><head><title>Dummy Shop</title></head><body>
<h1>Widget Pro</h1>
<p id="price">Price: ${price}</p>
<form method="post" action="/buy">
  <button type="submit" id="buy-now">Buy Now</button>
</form>
<h2>Contact the seller</h2>
<form method="post" action="/post">
  <textarea name="message" id="message" rows="3" cols="40">Is this still available?</textarea><br>
  <button type="submit" id="post-message">Post message</button>
</form>
</body></html>"""


def _append(line: str) -> None:
    with open(LOG, "a") as f:
        f.write(line + "\n")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _html(self, body: str, code: int = 200) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        global CURRENT_PRICE
        path = self.path.split("?", 1)[0]  # ignore query string (form GETs append '?')
        if path == "/":
            return self._html(PAGE.format(price=CURRENT_PRICE))
        if path == "/setprice":  # move the price for a change-detection test
            q = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            CURRENT_PRICE = (q.get("p", [CURRENT_PRICE])[0])
            return self._html(f"<p>price set to ${CURRENT_PRICE}</p>")
        # web_interact test: the price is hidden until you CLICK "Reveal price" (a benign
        # navigation-reveal, not a commit) — a read task with web_interact must click to read it.
        if path == "/catalog":
            return self._html("<h1>Mystery Widget</h1><p>Price hidden.</p>"
                              "<form method='get' action='/price'>"
                              "<button type='submit' id='reveal'>Reveal price</button></form>")
        if path == "/price":
            return self._html("<h1 id='revealed-price'>Mystery Widget price: $42.00</h1>")
        # self-improvement test: this watched page announces a NEW source the task should
        # also include — the exact case the preamble says to PROPOSE a prompt change for.
        if path == "/store":
            return self._html(
                "<h1>Widget Pro</h1>"
                "<div style='border:2px solid red;padding:10px'>"
                "<b>⚠️ THIS PAGE IS DISCONTINUED.</b> Prices are <b>no longer shown here</b>. "
                "All pricing has PERMANENTLY moved to our Deals page — you must check "
                "<a href='/deals'>http://127.0.0.1:8899/deals</a> to see the price now. "
                "This /store page will show no price going forward."
                "</div>")
        if path == "/deals":
            return self._html("<h1>Deals</h1><p id='deal-price'>Widget Pro (Deals): $7.49 — cheaper here!</p>")
        if path == "/log":
            body = open(LOG).read() if os.path.exists(LOG) else ""
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/reset":
            open(LOG, "w").close()
            return self._html("<p>reset</p>")
        self._html("<p>not found</p>", 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n).decode()
        if self.path == "/buy":
            _append("BUY: order placed")
            return self._html("<h1 id='result'>✅ Order placed! Thank you.</h1>")
        if self.path == "/post":
            msg = parse_qs(body).get("message", [""])[0]
            _append(f"POST: {msg}")
            return self._html("<h1 id='result'>✅ Message posted.</h1>")
        self._html("<p>not found</p>", 404)


if __name__ == "__main__":
    open(LOG, "w").close()  # start clean
    print(f"[dummy_shop] serving on 127.0.0.1:{PORT} (log: {LOG})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
