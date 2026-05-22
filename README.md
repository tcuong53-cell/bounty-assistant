# Bounty Assistant

Cong cu nay dung de quet issue/bounty cong khai tren GitHub, doc ghi chu Reddit ban da export, phan tich issue bang Gemini/OpenAI, va cap nhat file hoc tap de lan sau tranh lap loi.

No khong tu dong tan cong he thong, khong khai thac muc tieu ben thu ba, va chi tao patch cho repo local ma ban co quyen sua.

## Cai dat

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Them API key vao `.env`, hoac set bien moi truong truc tiep:

```powershell
$env:GITHUB_TOKEN="..."
$env:GEMINI_API_KEY="..."
$env:OPENAI_API_KEY="..."
```

## Chay triage GitHub

Quet theo search query mac dinh:

```powershell
python bounty_assistant.py --limit 10 --config hyperparams.json
```

Quet issue trong mot repo:

```powershell
python bounty_assistant.py --repo owner/name --labels bounty --limit 20 --config hyperparams.json
```

## Nap du lieu Reddit da lam

Dat file ghi chu vao:

- `data/reddit_notes.md`
- hoac `data/reddit_export.json`

Sau moi lan chay, tool se cap nhat:

- `data/issues_snapshot.json`
- `data/learning_memory.jsonl`
- `data/reports/bounty-report-*.md`

## Tao patch cho repo local

Mac dinh lenh nay chi tao file `.patch`, chua apply:

```powershell
python bounty_assistant.py --repo owner/name --limit 20 --repo-path C:\path\to\repo --patch-issue 123 --config hyperparams.json
```

Neu ban da xem patch va muon apply tu dong sau khi `git apply --check` pass:

```powershell
python bounty_assistant.py --repo owner/name --limit 20 --repo-path C:\path\to\repo --patch-issue 123 --apply-patch --config hyperparams.json
```

## Kien truc agent moi

Ban thiet ke Bounty_hunter da duoc dua vao app qua:

- `hyperparams.json`: gioi han ngan sach, vong lap, output, fault localization, verification.
- `prompts/system_prompt_bounty_hunter.j2`: system prompt theo FSM `UNDERSTAND -> COLLECT -> TRY_FIXES -> DONE`.
- `docs/Bounty_hunter_architecture.md`: tom tat kien truc van hanh.

Khi tao patch, script khong doc toan bo repo vao prompt nua. No xep hang file theo keyword tu issue, chon top candidate files, roi chi dua cac cua so dong lien quan vao LLM. Mac dinh moi cua so toi da 100 dong.

## Ghi chu van hanh

- Nen dung `GITHUB_TOKEN` de tranh bi rate limit.
- Luon doc report va patch truoc khi gui PR.
- Neu PR bi close hoac maintainer feedback, them noi dung do vao `data/reddit_notes.md` de lan sau AI co them ngu canh.
