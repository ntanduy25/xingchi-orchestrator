# XingChi Orchestrator (`gpt-6.1-sol` for Antigravity)

Plugin cho **Google Antigravity** (App, CLI, IDE) tích hợp model **`gpt-6.1-sol`** qua cổng **XingChi API** (`https://api.xingchiapi.com/v1`), đi kèm luồng điều phối kiểu **Orchestrator** (`/xingchi-orchestrator`):

- **Planner, Security Gatekeeper & Verifier**: Model chủ hiện tại mà bạn đang chọn trong Antigravity.
- **Executor**: `gpt-6.1-sol` của XingChi qua MCP `xingchi_gpt` hoặc CLI `xingchi.py`.

> **Tại sao dùng Codex CLI runtime tách biệt?**  
> `api.xingchiapi.com` đã tắt `/v1/chat/completions` và chặn các script/SDK gọi trực tiếp `/v1/responses` (`client_not_allowed`). Plugin bọc `codex exec` chính thức với một `CODEX_HOME` tách biệt (`~/.gemini/antigravity/plugin_data/xingchi/codex_home`), không làm thay đổi cấu hình `~/.codex/config.toml` cá nhân của bạn.

---

## Tính năng chính

- **Skill `/xingchi-orchestrator`**:
  - Phân tích read-only & lập kế hoạch **chi tiết theo từng bước** (file & symbol mục tiêu, signature, contract dữ liệu, edge case, ràng buộc ngoài phạm vi, lệnh kiểm thử) trước khi giao `gpt-6.1-sol` thực thi.
  - Mặc định chạy `gpt-6.1-sol` ở mức độ suy nghĩ **`ultra`** (`reasoning_effort="ultra"` / `--effort ultra`, với timeout mặc định `300`s mỗi attempt) trừ khi người dùng chỉ định mức khác (`low` | `medium` | `high` | `xhigh` | `max`).
  - **Mandatory Security Gate**: Kiểm duyệt rò rỉ thông tin nhạy cảm (`XINGCHI_API_KEY`, `.env`, token, credentials, private key) và thao tác rủi ro trước khi gửi ra `api.xingchiapi.com`; trên Windows **không tự động cấp `sandbox="full-access"`** cho tác vụ nhạy cảm/bảo mật.
  - **Tự kết nối lại & khôi phục an toàn**: Tự retry khi gặp `transient_network_error` (mất kết nối, timeout, stream đứt, HTTP 429/5xx) với exponential backoff + jitter và ping `/v1/models`; kiểm tra `git status` / `git diff` trước khi tiếp nối file đang sửa dở.
- **MCP Server (`xingchi_gpt`)**:
  - `xingchi_ask`: Hỏi đáp, phân tích hoặc ủy quyền sửa code cho `gpt-6.1-sol` (`workdir`, `sandbox`: `read-only` | `workspace-write` | `full-access`, `reasoning_effort`: `low` | `medium` | `high` | `xhigh` | `max` | `ultra`, `web_search`, `images`, `timeout`, `max_retries`).
  - `xingchi_review`: Review thay đổi Git (`--uncommitted`, `--base`, `--commit`, hỗ trợ `reasoning_effort`, `timeout`, `max_retries`).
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
| `XINGCHI_MAX_RETRIES` | `3` | Số lần tự retry khi rớt kết nối / 429 / 5xx |
| `XINGCHI_RETRY_BASE_DELAY` | `1.5` | Độ trễ nền (giây) cho exponential backoff + jitter |
| `XINGCHI_CODEX_HOME` | `~/.gemini/antigravity/plugin_data/xingchi/codex_home` | Thư mục `CODEX_HOME` tách biệt |

## Giấy phép

[MIT](LICENSE)
