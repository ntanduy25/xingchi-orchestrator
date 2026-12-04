# XingChi Orchestrator (`gpt-6.1-sol` for Antigravity)

Plugin cho **Google Antigravity** (App, CLI, IDE) tích hợp model **`gpt-6.1-sol`** qua cổng **XingChi API** (`https://api.xingchiapi.com/v1`), đi kèm luồng điều phối tiết kiệm token kiểu **Thin-Orchestrator** (`/xingchi-orchestrator`):

- **Thin Approver, Security Gatekeeper & Final Sign-Off**: Model chủ hiện tại mà bạn đang chọn trong Antigravity (giữ context gọn, không đọc tràn lan codebase/diff).
- **Heavy Explorer, Plan Drafter, Executor, Self-Tester & Diff Reviewer**: `gpt-6.1-sol` của XingChi (`reasoning_effort="ultra"`) qua MCP `xingchi_gpt` hoặc CLI `xingchi.py`.

> **Tại sao dùng Codex CLI runtime tách biệt?**  
> `api.xingchiapi.com` đã tắt `/v1/chat/completions` và chặn các script/SDK gọi trực tiếp `/v1/responses` (`client_not_allowed`). Plugin bọc `codex exec` chính thức với một `CODEX_HOME` tách biệt (`~/.gemini/antigravity/plugin_data/xingchi/codex_home`), không làm thay đổi cấu hình `~/.codex/config.toml` cá nhân của bạn.

---

## Tính năng chính

- **Skill `/xingchi-orchestrator` (Thin-Orchestrator — tối ưu token Antigravity & chạy song song đa agent)**:
  - **Chạy song song đa agent XingChi (`xingchi_batch` / `xingchi.py batch`)**: Chạy đồng thời tối đa **8** agent XingChi (mặc định `4`, chỉnh qua `XINGCHI_MAX_CONCURRENCY` hoặc `max_concurrency`) để khảo sát nhiều module ở Phase 1, code các nhóm file tách biệt ở Phase 3, và review đa góc nhìn độc lập ở Phase 4.
  - **Kiểm soát chính xác & nghiệm thu ngữ nghĩa khi chạy song song**: Với các worker có quyền ghi trong cùng repo, bắt buộc khai báo `allowed_files` **không giao nhau**; tự tăng đợt song song theo wave (`min(4, max_concurrency)` tăng dần) và tạm dừng các task còn lại (`skipped: true`, `stop_reason: "rate_limit"`) nếu gặp 429; kiểm tra ngữ nghĩa JSON đầu ra (`execute` bắt buộc `status="completed"`, không có `blockers`, có `checks` đều `passed`, `changed_files` khớp thay đổi thật trên đĩa kể cả file nhị phân/bị `.gitignore` qua `scoped_file_hashes`; `review` không mâu thuẫn `verdict` vs `findings`).
  - **Bắt buộc XingChi tự kiểm thử kỹ trước khi bàn giao Antigravity**: Trước khi đưa plan cho Antigravity duyệt, XingChi phải kiểm chứng file/symbol/test nền thật trên đĩa; sau khi chạy song song sửa code, `xingchi_batch` tự chạy `verify_commands` (build + lint + test tích hợp, có chặn lệnh phá hủy) và các reviewer độc lập — chỉ bàn giao Antigravity duyệt chốt khi toàn bộ kiểm thử đã xanh.
  - **Mandatory Security Gate 2 chiều (cả trong prompt, output và môi trường tiến trình)**: Quét lộ secret ở cả prompt đầu vào lẫn output trả về (`security_error`), lọc tối thiểu biến môi trường truyền vào worker (`_build_codex_env`), tắt retry/plugins/hooks thừa trong `config.toml` tách biệt, ép `plan`/`review` luôn `read-only` độc lập, chặn `workdir` hệ thống/nhạy cảm khi bật quyền ghi và chặn lệnh phá hủy trong `verify_commands`; trên Windows **không tự động cấp `sandbox="full-access"`** cho tác vụ nhạy cảm/bảo mật.
  - **Tự sinh ảnh bằng code & tự soi ảnh lỗi bên XingChi**: Với banner, thumbnail, infographic, slide, sơ đồ, biểu đồ, logo phẳng/icon, XingChi tự viết & chạy code render (HTML/CSS + Playwright, SVG, hoặc Python `matplotlib`/`Pillow`), xác minh file ảnh trên đĩa qua `scoped_file_hashes`, rồi tự gửi lại file `.png` vào `xingchi_ask(images=[...])` để tự kiểm tra tràn chữ/bố cục và sửa trước khi bàn giao Antigravity.
  - **Tự kết nối lại, hạ bậc thông minh & chống retry mù an toàn**: Mặc định timeout `900`s (15 phút) mỗi lần thử `max`/`ultra`, `overall_deadline` `1680`s (28 phút < trần MCP `1800`s); nếu `ultra` bị timeout khi chưa sửa file và `/v1/models` vẫn sống sẽ tự hạ bậc `ultra -> max -> xhigh` (cấu hình qua `XINGCHI_TIMEOUT_FALLBACK_EFFORT`), bỏ qua retry vô ích khi thời gian còn lại ngắn hơn cửa sổ vừa timeout, và dừng retry ngay (`partial_writes_detected: true`) nếu file thuộc phạm vi ghi đã bị sửa dở.
- **MCP Server (`xingchi_gpt`)**:
  - `xingchi_ask`: Hỏi đáp, lập plan hoặc ủy quyền sửa code cho `gpt-6.1-sol` (`workdir`, `sandbox`, `reasoning_effort`, `response_mode`, `persist_session`, `resume_session_id`, `allowed_files`, `web_search`, `images`, `timeout`, `overall_deadline`, `max_output_chars`, `max_retries`).
  - `xingchi_batch`: Chạy song song 1–12 tác vụ XingChi (`max_concurrency`: `1..8`, mặc định `4`), ép `allowed_files` tách biệt khi ghi song song và hỗ trợ `verify_commands` kiểm thử tích hợp tự động sau batch.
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
| `XINGCHI_DEEP_ATTEMPT_TIMEOUT` | `900` | Timeout mỗi lần thử (giây) cho mức `max`/`ultra` |
| `XINGCHI_OVERALL_DEADLINE` | `1680` | Tổng thời gian tối đa (giây) qua các lần retry (dưới trần MCP `1800`s) |
| `XINGCHI_TIMEOUT_FALLBACK_EFFORT` | `auto` | Hạ bậc effort sau timeout sạch khi `/v1/models` OK (`auto`: `ultra->max->xhigh`, hoặc chỉ định mức cụ thể / `none`) |
| `XINGCHI_MAX_OUTPUT_CHARS` | `12000` | Cắt gọn output vượt ngưỡng ký tự và lưu bản đầy đủ vào `runs/` (`0` để tắt) |
| `XINGCHI_MAX_CONCURRENCY` | `4` | Số agent XingChi chạy song song tối đa trong `xingchi_batch` (`1..8`) |
| `XINGCHI_MAX_RETRIES` | `3` | Số lần tự retry khi rớt kết nối / 429 / 5xx |
| `XINGCHI_RETRY_BASE_DELAY` | `1.5` | Độ trễ nền (giây) cho exponential backoff + jitter |
| `XINGCHI_CODEX_HOME` | `~/.gemini/antigravity/plugin_data/xingchi/codex_home` | Thư mục `CODEX_HOME` tách biệt |

## Giấy phép

[MIT](LICENSE)
