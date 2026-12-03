# XingChi Orchestrator (`gpt-6.1-sol` for Antigravity)

Plugin cho **Google Antigravity** (App, CLI, IDE) tích hợp model **`gpt-6.1-sol`** qua cổng **XingChi API** (`https://api.xingchiapi.com/v1`), đi kèm luồng điều phối tiết kiệm token kiểu **Thin-Orchestrator** (`/xingchi-orchestrator`):

- **Thin Approver, Security Gatekeeper & Final Sign-Off**: Model chủ hiện tại mà bạn đang chọn trong Antigravity (giữ context gọn, không đọc tràn lan codebase/diff).
- **Heavy Explorer, Plan Drafter, Executor, Self-Tester & Diff Reviewer**: `gpt-6.1-sol` của XingChi (`reasoning_effort="ultra"`) qua MCP `xingchi_gpt` hoặc CLI `xingchi.py`.

> **Tại sao dùng Codex CLI runtime tách biệt?**  
> `api.xingchiapi.com` đã tắt `/v1/chat/completions` và chặn các script/SDK gọi trực tiếp `/v1/responses` (`client_not_allowed`). Plugin bọc `codex exec` chính thức với một `CODEX_HOME` tách biệt (`~/.gemini/antigravity/plugin_data/xingchi/codex_home`), không làm thay đổi cấu hình `~/.codex/config.toml` cá nhân của bạn.

---

## Tính năng chính

- **Skill `/xingchi-orchestrator` (Thin-Orchestrator — tối ưu token Antigravity)**:
  - **XingChi đọc repo & viết plan `read-only`** (`ultra`, `--mode plan` JSON schema): `gpt-6.1-sol` tự khảo sát codebase và trả về bản kế hoạch chi tiết có cấu trúc (file & symbol, bước thực hiện, cờ rủi ro, lệnh test).
  - **Antigravity duyệt plan & Mandatory Security Gate (cả trong prompt và trong code)**: Model chủ duyệt/chỉnh plan; tầng runtime `xingchi.py` chủ động quét lộ secret (`security_error`) và chặn `workdir` hệ thống/nhạy cảm khi bật quyền ghi; trên Windows **không tự động cấp `sandbox="full-access"`** cho tác vụ nhạy cảm/bảo mật.
  - **XingChi code + tự test + review**: `gpt-6.1-sol` mặc định chạy ở mức suy nghĩ **`ultra`** (`reasoning_effort="ultra"` / `--effort ultra`, timeout `300`s, `overall_deadline` `540`s < trần MCP `600`s), dùng `--mode execute` + `allowed_files` + `persist_session` để tự sửa code, tự chạy test/lint và tái sử dụng phiên (`resume_session_id`) khi sửa lỗi nối tiếp; tự động trả kèm `_meta` (`changed_files`, `out_of_scope_files`, `git_diff_stat`) và lưu full log vào `runs/` nếu output quá dài. Sau đó gọi `xingchi_review` độc lập (`--mode review`, không dùng resume) cho Antigravity nghiệm thu gọn.
  - **Tự kết nối lại & chống retry mù an toàn**: Tự retry khi gặp `transient_network_error` với exponential backoff + jitter và ping `/v1/models`; nếu phiên có quyền ghi đã sửa dở file trên ổ đĩa, dừng retry ngay (`partial_writes_detected: true`) để tránh ghi đè hỏng code.
- **MCP Server (`xingchi_gpt`)**:
  - `xingchi_ask`: Hỏi đáp, lập plan hoặc ủy quyền sửa code cho `gpt-6.1-sol` (`workdir`, `sandbox`, `reasoning_effort`, `response_mode`: `text` | `plan` | `execute` | `review`, `persist_session`, `resume_session_id`, `allowed_files`, `web_search`, `images`, `timeout`, `overall_deadline`, `max_output_chars`, `max_retries`).
  - `xingchi_review`: Review thay đổi Git độc lập (`--uncommitted`, `--base`, `--commit`, hỗ trợ `reasoning_effort`, `response_mode`: `text` | `review`, `timeout`, `overall_deadline`, `max_output_chars`, `max_retries`).
  - `xingchi_models`: Liệt kê model từ `GET /v1/models`.
- **Skill `xingchi-api` & CLI `xingchi.py`**: Gọi trực tiếp từ terminal hoặc fallback khi không dùng MCP.
- **Global Rules (`rules/AGENTS.md`)**: Tự động áp dụng cho toàn bộ project trong Antigravity.

---

## Yêu cầu hệ thống

1. **Google Antigravity** (App, CLI `agy`, hoặc IDE).
2. **OpenAI Codex CLI** (`codex` đã cài đặt và nằm trên `PATH`, hoặc ở đường dẫn cài đặt chuẩn trên Windows).
3. **Python 3.10+** (`python` trên `PATH`; thư viện chuẩn không phụ thuộc ngoài, khuyến nghị có `certifi` cho HTTPS).
4. **XingChi API Key** (`XINGCHI_API_KEY`).

---

## Cài đặt

### 1. Clone plugin vào thư mục plugin toàn cục của Antigravity

- **macOS / Linux:**
  ```bash
  mkdir -p ~/.gemini/config/plugins
  git clone https://github.com/ntanduy25/xingchi-orchestrator.git ~/.gemini/config/plugins/xingchi
  ```

- **Windows (PowerShell):**
  ```powershell
  New-Item -ItemType Directory -Force "$env:USERPROFILE\.gemini\config\plugins" | Out-Null
  git clone https://github.com/ntanduy25/xingchi-orchestrator.git "$env:USERPROFILE\.gemini\config\plugins\xingchi"
  ```

### 2. Thiết lập biến môi trường `XINGCHI_API_KEY`

Không lưu trực tiếp API key vào file trong plugin. Hãy đặt vào biến môi trường:

- **Windows (PowerShell — lưu cố định cho User):**
  ```powershell
  [Environment]::SetEnvironmentVariable("XINGCHI_API_KEY", "sk-your-api-key", "User")
  ```
- **macOS / Linux (`~/.zshrc` hoặc `~/.bashrc`):**
  ```bash
  export XINGCHI_API_KEY="sk-your-api-key"
  ```

### 3. Kiểm tra cài đặt

```bash
# Kiểm tra plugin với Antigravity CLI (nếu có)
agy plugin validate --strict ~/.gemini/config/plugins/xingchi

# Kiểm tra môi trường runtime (Codex CLI, CODEX_HOME, XINGCHI_API_KEY)
python ~/.gemini/config/plugins/xingchi/skills/xingchi-api/scripts/xingchi.py doctor
python ~/.gemini/config/plugins/xingchi/skills/xingchi-api/scripts/xingchi.py models
```

*(Trên Windows PowerShell thay `~` bằng `$env:USERPROFILE`.)*

---

## Cách sử dụng

Sau khi cài đặt, mở cuộc trò chuyện mới trong Antigravity (plugin tự động nạp cho mọi project):

- **Điều phối kiểu Orchestrator (`/xingchi-orchestrator`):**
  > `/xingchi-orchestrator Phân tích module auth hiện tại và giao gpt-6.1-sol bổ sung unit test`  
  hoặc yêu cầu tự nhiên: *"Hãy phân tích yêu cầu này rồi giao gpt-6.1-sol thực thi sửa code và kiểm tra lại."*
- **Hỏi đáp / review trực tiếp (`xingchi-api` / MCP `xingchi_gpt`):**
  - *"Hỏi gpt-6.1-sol qua XingChi đánh giá thiết kế API này."*
  - *"Dùng gpt-6.1-sol review các thay đổi git chưa commit trong repo."*

### Dùng nhanh qua CLI `xingchi.py`

```bash
# Hỏi đáp (read-only)
python ~/.gemini/config/plugins/xingchi/skills/xingchi-api/scripts/xingchi.py ask \
  --prompt "Giải thích ưu/nhược điểm của cách caching này."

# Giao sửa file trong workspace (Windows dùng --sandbox full-access; macOS/Linux dùng workspace-write)
python ~/.gemini/config/plugins/xingchi/skills/xingchi-api/scripts/xingchi.py ask \
  --workdir . \
  --sandbox workspace-write \
  --effort high \
  --prompt "Cập nhật hàm validate_token trong auth.py và báo lại các file đã sửa."

# Review thay đổi git chưa commit
python ~/.gemini/config/plugins/xingchi/skills/xingchi-api/scripts/xingchi.py review --workdir .
```

---

## Tùy biến qua biến môi trường (tùy chọn)

| Biến | Mặc định | Mô tả |
| :--- | :--- | :--- |
| `XINGCHI_API_KEY` | *(bắt buộc)* | API key cho `api.xingchiapi.com` |
| `XINGCHI_BASE_URL` | `https://api.xingchiapi.com/v1` | URL cổng API |
| `XINGCHI_DEFAULT_MODEL` | `gpt-6.1-sol` | Model mặc định |
| `XINGCHI_DEFAULT_EFFORT` | *(không đặt)* | Mức độ suy nghĩ mặc định toàn cục (`low` \| `medium` \| `high` \| `xhigh` \| `max` \| `ultra`); `/xingchi-orchestrator` luôn dùng `ultra` |
| `XINGCHI_PLAN_EFFORT` | *(theo `DEFAULT_EFFORT`)* | Ghi đè effort riêng cho bước lập plan (`--mode plan`) |
| `XINGCHI_EXEC_EFFORT` | *(theo `DEFAULT_EFFORT`)* | Ghi đè effort riêng cho bước thực thi (`--mode execute` / ghi file) |
| `XINGCHI_REVIEW_EFFORT` | *(theo `DEFAULT_EFFORT`)* | Ghi đè effort riêng cho bước review (`xingchi_review` / `--mode review`) |
| `XINGCHI_OVERALL_DEADLINE` | `540` | Tổng thời gian tối đa (giây) qua các lần retry |
| `XINGCHI_MAX_OUTPUT_CHARS` | `12000` | Cắt gọn output vượt ngưỡng ký tự và lưu bản đầy đủ vào `runs/` (`0` để tắt) |
| `XINGCHI_MAX_RETRIES` | `3` | Số lần tự retry khi rớt kết nối / 429 / 5xx |
| `XINGCHI_RETRY_BASE_DELAY` | `1.5` | Độ trễ nền (giây) cho exponential backoff + jitter |
| `XINGCHI_CODEX_HOME` | `~/.gemini/antigravity/plugin_data/xingchi/codex_home` | Thư mục `CODEX_HOME` tách biệt |

## Giấy phép

[MIT](LICENSE)
