from flask import Flask, jsonify, render_template
from prediction import load, dashboard

app = Flask(__name__)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/dashboard")
def api_dashboard():
    return jsonify(dashboard(load()))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)