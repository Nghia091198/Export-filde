"""
Theme Component Extractor — Flask API
Deploy trên Render.com free tier

Endpoint:
  POST /extract
    - multipart/form-data: field "file" là incoming.zip
    - Returns: incoming_out.zip (binary)

  GET /health
    - Returns: {"status": "ok"}
"""

import os
import shutil
import tempfile
import traceback
from pathlib import Path

from flask_cors import CORS

from extract_components_slim import unzip_incoming, process_theme, build_output_zip

CORS(app, origins=[
    "https://tyt-fashion.myharavan.com",
    "https://www.tyt-fashion.myharavan.com"
])CORS(app, origins=[
    "https://tyt-fashion.myharavan.com",
    "https://www.tyt-fashion.myharavan.com"
])

# Giới hạn upload 200MB
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

API_KEY = os.environ.get("API_KEY", "")  # set trên Render dashboard


def check_api_key():
    if not API_KEY:
        return None  # không bật auth nếu chưa set
    key = request.headers.get("X-API-Key") or request.args.get("api_key")
    if key != API_KEY:
        return jsonify({"error": "Unauthorized"}), 401
    return None


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


@app.route("/extract", methods=["POST"])
def extract():
    # Auth check
    err = check_api_key()
    if err:
        return err

    # Validate file
    if "file" not in request.files:
        return jsonify({"error": "Missing field: file"}), 400

    uploaded = request.files["file"]
    if not uploaded.filename.lower().endswith(".zip"):
        return jsonify({"error": "File phải là .zip"}), 400

    # Tạo workspace tạm riêng cho mỗi request
    workspace = Path(tempfile.mkdtemp(prefix="theme_work_"))
    try:
        # Lưu file upload
        incoming_zip = workspace / "incoming.zip"
        uploaded.save(str(incoming_zip))

        # Giải nén + tìm themes
        jobs = unzip_incoming(incoming_zip, workspace)
        if not jobs:
            return jsonify({"error": "Không tìm thấy theme hợp lệ trong zip"}), 422

        # Tách modules
        components_dir = workspace / "components"
        for theme_dir, label in jobs:
            process_theme(theme_dir, label, components_dir)

        # Build output zip
        output_zip = workspace / "incoming_out.zip"
        build_output_zip(components_dir, output_zip)

        if not output_zip.exists():
            return jsonify({"error": "Không tạo được output zip"}), 500

        # Trả file về
        return send_file(
            str(output_zip),
            mimetype="application/zip",
            as_attachment=True,
            download_name="incoming_out.zip",
        )

    except Exception:
        tb = traceback.format_exc()
        print(f"[ERROR] {tb}")
        return jsonify({"error": "Internal server error", "detail": tb}), 500

    finally:
        # Dọn workspace dù thành công hay lỗi
        shutil.rmtree(workspace, ignore_errors=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
