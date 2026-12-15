import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask, jsonify, render_template, request

import db
import plaid_client

app = Flask(__name__)


@app.route("/")
def index():
    return render_template("link.html")


@app.route("/api/linked_institutions")
def linked_institutions():
    db.init_db()
    with db.get_conn() as conn:
        rows = db.list_items_public(conn)
    return jsonify([dict(r) for r in rows])


@app.route("/api/create_link_token", methods=["POST"])
def create_link_token():
    body = request.get_json(silent=True) or {}
    flavor = body.get("flavor", "bank")
    item_id = body.get("item_id")  # present => update mode, add accounts to this existing item
    try:
        update_access_token = None
        if item_id:
            db.init_db()
            with db.get_conn() as conn:
                item = db.get_item(conn, item_id)
            if item is None:
                return jsonify({"error": "unknown item_id"}), 404
            update_access_token = item["access_token"]
        link_token = plaid_client.create_link_token(flavor=flavor, update_access_token=update_access_token)
        return jsonify({"link_token": link_token})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/exchange_public_token", methods=["POST"])
def exchange_public_token():
    body = request.get_json(force=True)
    public_token = body["public_token"]
    institution_name = body.get("institution_name")
    try:
        access_token, item_id = plaid_client.exchange_public_token(public_token)
        db.init_db()
        with db.get_conn() as conn:
            db.upsert_item(conn, item_id, access_token, institution_name)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


if __name__ == "__main__":
    port = int(os.environ.get("LINK_SERVER_PORT", 5001))
    app.run(port=port, debug=True)
