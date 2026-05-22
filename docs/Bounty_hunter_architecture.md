# Bounty_hunter Architecture

Tai lieu nay tom tat cach ban thiet ke AI agent duoc dua vao app hien tai.

## Core Strategy

Bounty_hunter dung huong procedural/FSM thay vi de LLM tu do chay terminal lien tuc. Dieu nay giam token, giam lap vo han, va de audit hon.

Trang thai chinh:

1. `UNDERSTAND`: doc issue, tao gia thuyet loi.
2. `COLLECT`: dinh vi file/function/line bang output co gioi han.
3. `TRY_FIXES`: tao unified diff nho nhat co the.
4. `DONE`: ghi report, learning memory, va patch artifact.

## Fault Localization

Script khong dua toan bo repo vao prompt. No:

1. Tach keyword tu title/body issue.
2. Cham diem file theo ten file va noi dung.
3. Chon top candidate files.
4. Render cua so dong quanh cac line match, mac dinh 100 dong.

Thong so nam trong `hyperparams.json`:

- `fault_localization.max_candidate_files`
- `fault_localization.file_scan_char_limit`
- `fault_localization.window_lines`
- `fault_localization.max_context_chars`

## ACI Boundaries

Tool output duoc gioi han boi:

- `compaction_pipeline.tool_output_char_limit`
- `fault_localization.max_context_chars`

Patch generation chi tao file `.patch` mac dinh. Chi apply khi nguoi dung truyen `--apply-patch`, va script chay `git apply --check` truoc.

## Human-in-the-loop

App khong tu dong merge code. Dong chay de xuat:

1. Quet issue GitHub.
2. Viet report uu tien.
3. Tao patch cho repo local duoc chi dinh.
4. Nguoi dung review patch.
5. Neu can, apply patch va tu tao PR bang workflow rieng.
