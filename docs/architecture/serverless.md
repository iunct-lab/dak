# DAK のサーバレス構成（AWS）— 設計と費用の概算

> Status: 実行環境を Lambda に決定（2026-10-08）、配置は §5 の 7 · 初版 2026-09-21
> 対象: ほかのアプリが標準の API として DAK を呼び、LLM 機能を使う用途。設計は特定の呼び出し元に依存しない。
> 前提: フロントエンドは呼び出し元のものだけ（DAK の BFF / HTMX と CLI は使わない）。
> 単価・対応リージョンは 2026-09-21 に公式ページで確認した値。数値は見積もり。ただし §3 の「S1 の実測」は 2026-10-07、「S2 の実測」と「イメージの大きさ」は 2026-10-08、§4 の「最小の呼び出しの上乗せ」は 2026-10-09、「実用途の実測」は 2026-10-26、「message threads の実測」は 2026-11-28 の実機の値。

## 0. 結論

1. **DAK は、用途ごとの専用コードを書かずに LLM 機能を使うための汎用 API とする。** 最小の呼び出しは、LLM を直接呼ぶ場合と同じ回数・同じトークンで済むべき。
   高度な機能（ツール、スキル、モード切替、A2A、検査と再試行）は、呼び出し元が有効にしたときだけ費用がかかる。
2. **最初の見積もりでは、今の DAK はこの条件を満たしていなかった。** DAK 経由は直接呼び出しの約 2 倍になった。
   原因は、エージェントであること自体ではなく、設定がプロセス全体で 1 通りに固定されていることにあった（§2）。これを直す PBI を切った（§5）。
   直した後の実測（§4 の「実用途の実測」）では、LLM の呼び出し回数は直接呼び出しと同じで、1 セッションの費用の差は約 3%（推論トークンのばらつきを含む）だった。
   ただし、ツールと出力スキーマを一緒に使うと、スキーマに合わない応答が検査されずに返る（§5 の 8）。
3. **サーバレスは成り立つ。** 1 回の呼び出しを「上限つき・状態を持たない」ものにすれば、Lambda でも AgentCore Runtime でも動く。
   費用はほぼ LLM で決まり、実行環境の費用は月 300 セッションでも Lambda で月 2 USD ほど（実測の所要時間から。§4）。
4. **決定と未決**（§6）: Global CRIS は許可（2026-09-21）。実行環境は Lambda（S1）に決めた（2026-10-08、実機での実現性検証の後）。

## 1. 想定する使い方（見積もりの仮定）

呼び出し元のアプリが、構造化された文書（JSON）を生成し、対話で直し、その文書について質問する、という使い方を仮定する。
生成 1 回・修正 10 回・質問 20 回を「1 セッション」と呼び、費用はこの単位で見積もる（呼び出し元から見た利用の単位。DAK / ADK のセッションとは別）。

| 操作 | 頻度（1 セッションあたり） | DAK への指定 |
|---|---|---|
| G: 初回生成 | 1 回 | 指示 = 生成の手順、出力スキーマ = 文書の形、検査 = 呼び出し元の検査。ツールなし |
| E: 対話での修正 | 10 回 | G と同じ指定に、現在の文書と依頼を渡す |
| Q: 質問 | 20 回 | 指示 = 回答用の短い指示、入力 = 文書と質問。ツールなし |
| （オプション）ツールを使う修正 | 必要なとき | 呼び出し元の MCP（例: 外部の検索）を渡す |

## 2. 今の DAK の制約

### DAK を通すと費用が増える原因

| 要因 | 現状（根拠） | 直す作業（§5 の順） |
|---|---|---|
| 指示と出力の形を、呼び出しごとに渡せない | 指示・ツール・モデル・MCP の接続先は、import 時の環境変数で固定（`agent/dak_agent/agent.py:40-100`）。ADK 2.8 の `/run` には `state_delta` / `custom_metadata` の受け口がある（`google/adk/cli/api_server.py:521-532`）が、使っていない | 2 |
| ツールの定義が毎回すべて載る | MCP の 8 ツールと内蔵ツール（`planner`、`switch_mode`、`list_skills`、`enable_skill`、`read_tool_output`）| 3 |
| ツールが確認待ちで止まる（実際は止まらない） | `agent/dak_agent/agent.py:45` の `require_confirmation=True` は `AdaptiveAgent` が捨てるので効かず、モデルに渡る MCP のツールセットは全部 `require_confirmation=False`（`docs/design/permission-boundary.md`）| 3 と、権限の仕組み（`docs/design/permission-boundary.md`） |
| 検査を LLM の往復でしか行えない | 検査をツールとして渡すと、通る場合も「ツール → 結果 → 最終応答」の往復が要る | 5 |
| キャッシュが効かない経路 | Luna のプロンプトキャッシュは Responses API だけで効く。LiteLLM の `bedrock/` の既定は Converse | プロンプトキャッシュの評価（`docs/design/prompt_cache_evaluation.md`） |
| モード切替の Meta-LLM | 切替のたびに 1 回（`agent/dak_agent/mode_manager.py:216`）。毎ターンではない（最初の見積もりでは多く数えていた）| 4（呼び出し元が有効にしたときだけ）|

上乗せが 0 であることは、CI の不変条件にする（§5 の 4）。

CI の統合テスト `tests/integration/test_minimal_overhead.py` が、指示と出力スキーマだけを渡し `dak:tools: []` でツールを選ばない呼び出しについて、次を毎回確かめる（fake-LLM が受け取ったリクエストを数える）。

- LLM の呼び出しは 1 回（Meta-LLM は同じモデル名で呼ぶので、Meta-LLM も 0 回）。リクエストにツールの定義が無い
- メッセージのトークン（`agent/dak_agent/harness.py::estimate_tokens` の見積もり）が、同じ指示と入力で LLM を直接呼んだ場合との差 **N = 20 トークン**以内。DAK 固有の差は、ADK がどのエージェントの指示にも足す 1 行（`You are an agent. Your internal name is "dak_agent".`）だけで、実測は 14（DAK 56 / 直接 42、2026-09-28）。20 はこの行の分とわずかな余裕で、これを超えたら DAK が何かを足している

### サーバレスで困る点

| 点 | 現状（根拠） | 直す作業（§5 の順） |
|---|---|---|
| プロセスに置いた状態 | 有効スキル（`agent/dak_agent/adaptive_agent.py:42`）、モード切替のフラグ（`agent/dak_agent/mode_manager.py:38-39`）、指示の直接書き換え（`agent/dak_agent/adaptive_agent.py:319`、`agent/dak_agent/skill_tools.py:212`）が、全セッションで共有される 1 インスタンスに載っている。**Docker でもセッションが混ざる不具合** | 1 |
| 1 ターンの上限が無い | `RunConfig` の指定が無い。ADK の `max_llm_calls` は、プロセス全体の `ADK_MAX_LLM_CALLS` でしか変えられない（DAK 独自の上限を足した: `call_config.md` の「1 ターンの上限」） | 5 |
| 開発用サーバで起動 | ADK の開発用アプリ（`get_fast_api_app(web=True, a2a=True)`）を uvicorn で動かす（`agent/dak_agent/server.py`、`agent/Dockerfile` の末尾）。`agent/entrypoint.sh` が `agent.json` をファイルに書く | 7 |
| シェル・ファイル系ツール | `mcp-server/main.py` の `run_command`（`shell=True`）。作業場所はバインドマウントの `/projects` | 3（呼び出しで外せる）|
| 起動の重さ | import 時に Langfuse の `auth_check`（通信あり、`agent/dak_agent/patches.py:179-186`）と、solana などの読み込み | 7 |

## 3. 構成案

### 共通: 呼び出し元との境界

```text
ブラウザ（呼び出し元の画面だけ）
  → CloudFront → API Gateway HTTP API → 呼び出し元の Lambda
       POST /v1/generate … ジョブを作る（202 と job id を返す）
       GET  /v1/jobs/{id} … ポーリング
  → DAK（S1 / S2）を IAM 認証で呼ぶ。1 回ごとに次を渡す
       指示・出力スキーマ・ツール（なし / 一部 / 呼び出し元の MCP）・モデル・上限・検査
  DAK → Bedrock bedrock-runtime（global.openai.gpt-5.6-luna）。実行ロールの bedrock:InvokeModel で呼び、API キーは作らない
```

- **非同期は必須。** API Gateway HTTP API の統合タイムアウトは 30 秒。約 4k トークンの JSON に推論分も加えて出力するには、数十秒かかる見込み（API Gateway を挟む場合。呼び出し元のジョブ Lambda が直接 `Invoke` で待つ形なら 30 秒に縛られない。§3 S1 の実測）。
- **会話の状態は呼び出し元が持つ。** 呼び出しごとに、必要な文脈（例: 現在の文書と直近の会話）を渡す。DAK は呼び出しの中だけのセッションで動かし、DB を置かない。
- **DAK は 1 つ配置すればよい。** 用途の違いは、呼び出しごとの指定で表す。呼び出し元の内部（DB など）には依存しない。

### S1: Lambda（コンテナイメージ）

- 呼び出し元が `InvokeFunction`（非同期の Event）で起動する。上限は 1 回 15 分、応答は 6 MB（ストリーミング時 20 MB）。
- 利点: 呼び出し元が Lambda なら、同じ仕組みで配置・運用できる。
- 欠点: A2A の task を複数回の呼び出しにまたがって保持できない。ジョブ管理を自前で作る。Event 呼び出しは応答を返さないので、結果は DynamoDB のジョブに書き、呼び出し元がポーリングする（「ジョブ」の節）。実測は下の表。

### S1 の実測（2026-10-07）

`agent/Dockerfile` に AWS Lambda Web Adapter を足した dev 用イメージ（arm64、メモリ 1,536 MB、タイムアウト 15 分）を ECR に置き、東京の Lambda に配置して、us-east-1 の Nemotron Super 3 120B（`bedrock/converse/nvidia.nemotron-super-3-120b`）を呼んだ。MCP サーバは置かず（`MCP_SERVER_URL` は届かない先）、セッションは `/tmp` の SQLite。モデルは Luna ではないので、時間は §4 の前提（Luna）にそのまま当てはまらない。各数値は 1 回の測定で、ばらつきは見ていない。

| 確かめたこと | 結果 |
|---|---|
| 1 ターンの実行 | 成功。`/run` が Nemotron の応答を返した。初回の呼び出し 15 秒、2 回目 0.8 秒（呼び出し側の時間と REPORT の Duration が一致）。初回が長い原因は未確認（MCP に届かない待ちを含む可能性。ローカルの同じイメージでは 11.8 秒だった） |
| コールドスタート | 初回の呼び出しは約 19 秒。最初の Init が Lambda の Init 上限 10 秒で打ち切られ、呼び出しの中で再実行された分を足した値。別のコンテナの Init は約 9 秒だった。上限に近いので余裕が少ない。原因（読み込む依存など）は未計測。同時に呼ばれたときのコールドスタートは測っていない |
| 30 秒を超えるターン（同期 Invoke） | 約 2,500 語の出力を求めて 379 秒、HTTP 200 で完了。直接の `Invoke` は API Gateway の 30 秒に縛られない |
| 30 秒を超えるターン（非同期 Event） | 同じ指示で `InvokeFunction` が 0.85 秒で 202 を返し、約 86 秒（約 11 秒間隔のポーリングで完了を見た時刻）で完了。同じ指示でも 86〜379 秒とばらついた。Event は応答を返さず、失敗時は既定で最大 2 回再試行される（二重実行になりうる。未実測） |
| 完了の受け取り（ポーリング） | `GET /apps/.../sessions/<id>` は、ターンの実行中は別のコンテナが受けて 404 になった（ログで確認。セッションがコンテナの `/tmp` にある）。完了後に同じコンテナへ届いた 1 回だけ 200。呼び出しごとのセッションで動かす方針（§3 共通）なら DAK のセッションをポーリングする設計にはならず、結果は呼び出し元が受ける経路（Destinations、または同期 `Invoke`）で決める |
| IAM 認証の呼び出し | `lambda:InvokeFunction` を持つロールは成功（200）、持たないロールは AccessDeniedException。別の Lambda からの呼び出しは、下の「dev での実機の確認」で確かめた |

イメージは、読み取り専用のルートファイルシステムで動かすため、`entrypoint.sh` が起動時に書く `agent.json` をビルド時に作り、`uv run` を使わず venv の uvicorn を直接起動した（`/tmp` 以外に書かない）。本番の構成では、この 2 点を引き継ぐかと、呼び出しごとのセッションなら `/tmp` の SQLite を外せるかを決める。

### Lambda の入口

`agent/dak_agent/lambda_handler.py` の `handler(event, context)`。`adk web` も HTTP サーバも使わず、1 回の呼び出しで 1 ターンを返す。

| | 形 |
|---|---|
| 入力 | `{"message": "<text>", "state_delta": {"dak:…": …}}`。`state_delta` は省略可で、`/run` と同じ `dak:` キー（`call_config.md`）。ターンをまたぐなら `session_id`（下の「セッション」） |
| 成功 | `{"status": "succeeded", "output": "<最終応答のテキスト>"}`。`turn_limit_exceeded` などのエラー JSON も `output` にそのまま入る（判定は呼び出し元） |
| 失敗 | `{"status": "failed", "error": "<例外のクラス名>"}`、または不正な入力で LLM を呼ぶ前に `"invalid_event"`。メッセージは本文を含みうるので返さず、ログにも出さない |
| トレース | 入力の `traceparent`（省略可）と、成功・失敗のどちらにも付く `trace_id`（下の「呼び出し元との契約」の 2 と 3） |

- `session_id` が無ければ、呼び出しごとに `InMemorySessionService` を作って捨てる。DB も `/tmp` の SQLite も使わず、表にも何も書かない
- モジュールの先頭では標準ライブラリだけを import し、`dak_agent.agent` は最初の呼び出しで読む。Init の上限 10 秒（上の実測）に載せないため
- `dak:tools` が無ければ `[]` を入れる。MCP サーバを配置しないので、届かない接続先を待たない（続きのセッションは前のターンの値を使う）
- 呼び出しの本文と `state_delta` の値はログに出さない
- トレースの送り先があると、`lambda_runtime.py` は応答を返した後、次の呼び出しを取りに行く前に span を送り終える（Lambda は次を待つ間プロセスを止めるので、残った span は次の呼び出しまで出ない。`lambda_runtime.py:98`、`test_spans_are_flushed_after_the_answer`）。呼び出し元は応答の本文を待たされないが、この時間は実行時間として数えられる。受け口が落ちているとき、1 回の送信で延びるのは、OTLP が `OTEL_EXPORTER_OTLP_TIMEOUT`（既定 10 秒）、LangFuse が `LANGFUSE_TIMEOUT`（既定 5 秒）まで。両方を設定すると順に送るので、足した時間になる
- モデルの API キーを Parameter Store から読める。`DAK_API_KEY_PARAMETER` にパラメータの**名前**を渡すと、最初の呼び出しで 1 回だけ読んで `ANTHROPIC_API_KEY` に入れる。値はテンプレート・イメージ・ログのどこにも書かない。実行ロールには、そのパラメータだけの `ssm:GetParameter` を許す。指定が無ければ何も読まない（Bedrock を実行ロールで呼ぶ構成）

#### ジョブ（非同期の受け取り）

結果の受け取りは「Event 呼び出し + 同じ関数の `op: get` でポーリング」に決めた（A2A の task は Lambda が呼び出しをまたいで持てず、Destinations は結果がジョブ ID でポーリングできないため）。

- 開始: `{"message": …, "job_id": "<id>"}` を `InvokeFunction`（Event）で呼ぶ。`job_id` があると、ターンの前に `DAK_TABLE` へ `pk = J#<job_id>`, `sk = JOB` を条件付きで書く（同じ `job_id` の 2 回目は実行せず `job_exists`）。終わると `succeeded`（`output`）か `failed`（`error`）に更新する。1 日後に TTL（`expires_at`）で消える
- 確認: `{"op": "get", "job_id": "<id>"}` を同期 `Invoke` で呼ぶと `{"job_id", "status", "output"?, "error"?, "trace_id"?}` を返す。`trace_id` はジョブを始めた呼び出しのもの（`not_found` には無い）。`succeeded` / `waiting` / `output_too_large` で終わったセッションのジョブは `session_id` を、`waiting` なら `pending` も返す（`output_too_large` では `pending` が落ちるので、続けるには次の `message` を送る）。期限切れの承認に答えたジョブは `observation: timed_out` も返す（`output_too_large` でも）
- 状態: `running` / `succeeded` / `waiting`（下の「セッション」）/ `failed` / `timed_out`（`running` のまま Lambda のタイムアウトの時刻を過ぎた。ターンの後の結果の書き込みに失敗したときも `running` のままなので同じく `timed_out` と読める。呼び出し元は再投入してよい）/ `not_found`
- 失敗の理由: `job_exists`、`table_not_configured`（`DAK_TABLE` が無い）、`output_too_large`（`output` と `pending` で 350 KB 超。DynamoDB の 1 件の上限 400 KB）、`invalid_event`、例外のクラス名

#### セッション（`session_id`）

`session_id`（と省略可の `user_id`。既定 `lambda`）を付けると、セッション（会話の履歴・state・承認待ちと質問）を `DAK_TABLE` に置き（`dynamodb_sessions.py`、最後の更新から 7 日で TTL）、次の同じ `session_id` の呼び出しが続きから動く。`job_id` と一緒に付けてよい。

- 錠: ターンの前に `pk = S#<app>#<user>#<session_id>`, `sk = LOCK` を条件付きで書き（無いか `lock_until` を過ぎている）、ターンの後に消す。`lock_until` は Lambda の残り時間までなので、タイムアウトで止まった錠も、消すのに失敗した錠（ログに残し、結果はそのまま返す）も残らない。取れなければ LLM を呼ばずに `{"status": "failed", "error": "session_busy"}`
- 結果: `{"status": "succeeded", "session_id", "output"}`。確認の要るツールか `ask_question` で止まったターンは `{"status": "waiting", "session_id", "output", "pending": [...]}`。`pending` の各項目は `GET /approvals` と同じ形（`id`・`session_id`・`kind`（`approval` / `question`）・`status`（`pending` / `timed_out`）など。`docs/design/approval-queue.md`）
- 答え: `{"op": "reply", "session_id", "approval_id": "<pending の id>", "mode": "once" | "always" | "reject", "reason"?}`（承認）か `{…, "answer": "<text>"}`（質問）。`POST /approvals/{id}/reply` と同じ判定で（入口ごとの違いは下の「2 つの入口の契約」の表）、保留に無い id は `not_found`、承認に `mode` が無い・質問に `answer` が無いと `invalid_event`。期限切れの承認は `timed_out` の答えで再開し、結果に `"observation": "timed_out"` が付く（もう一度答えない）。再開したターンがまた止まれば、ふたたび `waiting`。止まったジョブ（`job_id` 付き）は、答えた後も `op: get` が `waiting` のまま。再開したターンの結果は `op: reply` の戻り値か、`op: reply` に付けた新しい `job_id` で受け取る（同じ `job_id` は `job_exists`）
- アーティファクト（`read_tool_output` で読むツールの出力の全文）はターンをまたいで残らない
- 質問と答え（Enforcer Mode）: `ask_question` と `attempt_answer` は Enforcer Mode のときだけ組み込みツールに入る。テンプレートのパラメータ `EnforcerMode=true`（既定 `false`）で関数の `ENABLE_ENFORCER_MODE` になる。Enforcer Mode は文だけの応答を止めるので、呼び出しは `dak:tools` に `ask_question` と `attempt_answer` を入れる（入れないと答えを返せない。Lambda の `dak:tools` の既定は `[]` で、Enforcer Mode でも `attempt_answer` を自動では足さない — ツールを選ぶのは呼び出し元）。`attempt_answer` で終わったターンの `output` は、その `answer` の文（`confidence` / `sources_used` は返さない）。ジョブの `op: get` の `output` も同じ

### 2 つの入口の契約（Docker と Lambda）

DAK の呼び出し元が使う入口は 2 つある。Docker の DAK は HTTP（`agent/dak_agent/server.py`。ADK の FastAPI アプリに `/approvals` を足したもの）、Lambda の DAK は呼び出しの本文（`agent/dak_agent/lambda_handler.py`）で受ける。同じ働きが 2 つの入口でどう違うかを、この表で並べる。片方の入口を変えるときは、この表のその行と、もう片方の列を見る。

- 根拠の列の `<file>.py:<行>` は `agent/dak_agent/` の下のファイル、`test_…` は `agent/tests/`（`tests/integration/` と書いたものは統合テスト）のテスト
- 2 つの入口の振る舞いは揃えていない。違いはそのまま書いてある
- 並べるのは `/run`・`/run_sse`・`/approvals`（と、その前に要る ADK のセッションのルート）と Lambda の呼び出し。ADK の開発用のルート（`DAK_DEV_API=1` のもの）と A2A のルートは入れていない（下の表の「無い」は A2A のことを言っていない）
- Lambda の列の詳しい形は、上の「Lambda の入口」「ジョブ」「セッション」と下の「呼び出し元との契約」。Docker の承認の詳しい形は `docs/design/approval-queue.md`、`dak:` キーは `call_config.md`

| 項目 | Docker（`server.py`） | Lambda（`lambda_handler.py`） | 根拠 |
|---|---|---|---|
| 要求の入口 | HTTP。`POST /run`（応答は 1 つの JSON）と `POST /run_sse`（SSE）。ADK のルートで、`server.py` は ADK のアプリを組み立てて使う。本文のキーは `app_name`・`user_id`・`session_id`・`new_message`・`state_delta`（camelCase でも受ける） | Lambda の呼び出しの本文（event）。`handler`（同期と Event の呼び出し）と `stream`（本文に `"stream": true`。応答のストリーミング）。`op` が無ければ 1 ターン、`op: get` はジョブの確認、`op: reply` は答え。HTTP のルートは無い | `server.py:59`、`server.py:91`、`lambda_handler.py:206`、`lambda_handler.py:484`、`lambda_handler.py:503`、`lambda_runtime.py:79`。`test_approval_routes_are_added_next_to_adk_routes`、`test_handler_is_a_sync_wrapper`、`test_event_without_stream_is_one_json_as_before` |
| 発話と添付 | `new_message` に genai の Content（`{"role": "user", "parts": […]}`）。発話も添付も `parts` に入れる。`/run`・`/run_sse` の `new_message` の `parts`（`functionResponse` の中の `parts` も）に `fileData`（`file_data` でも）があると、ADK に渡す前に 400 で断る（ファイルは `inlineData` で中身を送る）。`server.py` のほかの検査は無い（形が Content でなければ ADK の検証で 422） | `message`（文字列。`op: reply` 以外では必須）と `parts`（省略可）。`parts` の各要素は `text` か `inlineData` のどちらか 1 つだけで、`message` の後ろに足す。ほかの形は `invalid_event` | `server.py:218`（答えが `/run` に渡す形）、`lambda_handler.py:257`、`lambda_handler.py:281`、`lambda_handler.py:324`、`server.py:111`、`server.py:134`。`test_run_refuses_a_file_uri`、`test_run_file_uri_check_accepts_inline_data`、`test_attachments_follow_the_message_in_order`、`test_attachment_other_than_text_or_inline_data_is_refused` |
| `state_delta` | `/run`・`/run_sse` の `state_delta`（`stateDelta` でも受ける）。DAK が所有するキー（ADK のスコープの接頭辞を外した名前が `dak_` で始まるキーと、計画のキー）があると、ADK に渡す前に 400 で断り、`detail` にそのキーの名前を返す。セッションを作る・書き換える要求（`POST`・`PATCH /apps/…/sessions…`）の state も同じに断る。`dak:tools` が無ければ、スキルとモードによる組み立てのまま | event の `state_delta`（辞書。camelCase の別名は無い）。DAK が所有するキーがあると、LLM を呼ばずに `invalid_event`（キーの名前は返さない）。`dak:tools` が無ければ `[]` を入れる（続きのセッションは前のターンの値）。`mcp_servers` と `dak:tools` を一緒に送ると `invalid_event`。`op: reply` の `state_delta` は読まない | `server.py:79`、`server.py:84`、`server.py:119`、`permission.py:147`、`lambda_handler.py:97`、`lambda_handler.py:254`、`lambda_handler.py:259`、`lambda_handler.py:263`。`test_caller_cannot_set_always_rules`、`test_caller_config_keys_still_accepted`、`test_owned_state_keys_are_refused_like_run`、`test_no_tools_declared_when_dak_tools_omitted` |
| セッションの続け方 | セッションは要る。先に ADK のセッションのルート（`POST /apps/{app}/users/{user}/sessions`）で作り、`/run` に同じ `session_id` を付けて続ける。無いセッションへの `/run`・`/run_sse` は 404。置き場は `SESSION_SERVICE_URI`。同じセッションのターンを 1 本にする錠は `/run` には無い（答えにだけある。下の「同時の答え」） | `session_id` は省略できる。無ければ呼び出しごとにメモリのセッションを作って捨てる。あれば `DAK_TABLE` に置き、無いセッションは作る（`op: reply` は作らずに `not_found`）。`user_id` の既定は `lambda`。ターンの前にセッションの錠を取り、取れなければ LLM を呼ばずに `session_busy`。`DAK_TABLE` が無ければ `table_not_configured` | `server.py:61`、`lambda_handler.py:243`、`lambda_handler.py:280`、`lambda_handler.py:351`、`lambda_handler.py:442`、`lambda_handler.py:447`、`lambda_handler.py:463`。`test_second_turn_with_session_id_carries_the_first`、`test_without_session_id_nothing_is_written`、`test_held_lock_refuses_a_second_turn_without_calling_the_llm`、`test_session_id_without_table_is_not_configured` |
| 承認と質問の一覧 | `GET /approvals?user_id=…&session_id=…`（`app_name` の既定は `dak_agent`）が保留の配列を返す。`GET /approvals/stream` は同じ一覧の変化を SSE（`approval.asked`・`approval.timed_out`・`approval.replied`）で送る。無いセッションは 404。期限切れは項目の `status` を `timed_out` にして示すだけで、消費しない（期限内は `pending`） | 一覧だけを読む入口は無い。止まったターンの結果（`status` が `waiting`）の `pending` で受け取る。ジョブなら `op: get` の `pending` でも読める。項目の形は Docker と同じ（`id`・`kind`・`session_id`・`status` など。`status` は `pending` か `timed_out`）。`pending` はターンが終わった時点の値で、期限はそのあと答えたときに判定し直す | `server.py:162`、`server.py:171`、`server.py:229`、`server.py:242`、`lambda_handler.py:156`、`lambda_handler.py:368`、`lambda_handler.py:466`、`lambda_handler.py:472`。`test_list_shows_the_pending_approval`、`test_list_marks_an_expired_approval_without_consuming_it`、`test_list_of_an_unknown_session_is_404`、`test_confirmation_waits_and_once_runs_the_tool`、`test_waiting_job_is_polled_with_its_pending_list` |
| 答え（形） | `POST /approvals/{id}/reply`。本文は `user_id`・`session_id`（必須）と `app_name`・`mode`・`reason`・`answer`。承認には `mode`（`once`・`always`・`reject`）と `reason`（既定は空の文字列。`null` は 422）、質問には `answer`。添付は付けられない（本文に `parts` を足しても読まれず、断られもしない） | `{"op": "reply", "session_id", "approval_id", …}` に `user_id`・`mode`・`reason`・`answer`・`parts`。`mode` の値は同じ。`reason` と `answer` の `null` は省略と同じ。`parts` は質問への答えにだけ付けられる（承認への答えに付けると `invalid_event`） | `server.py:179`、`server.py:188`、`lambda_handler.py:361`、`lambda_handler.py:378`、`lambda_handler.py:391`。`test_null_reason_and_answer_are_the_same_as_leaving_them_out`、`test_an_answer_to_a_question_carries_attachments`、`test_a_confirmation_reply_with_attachments_is_refused` |
| 答え（形が違う） | 知らない `mode`、承認に `mode` が無い、質問に `answer` が無い: 422 | 同じ 3 つとも `invalid_event` | `server.py:183`、`server.py:207`、`server.py:211`、`lambda_handler.py:363`、`lambda_handler.py:389`、`lambda_handler.py:392`。`test_reply_with_an_unknown_mode_is_422`、`test_reply_to_an_approval_needs_a_mode`、`test_reply_is_judged_like_the_server` |
| 答え（無い id） | 保留に無い id（答え済み・新しい発話で捨てられた・存在しない）は 404 で、何も流さない。無いセッションも 404 | 保留に無い id も、無いセッションも `not_found`。LLM を呼ばない | `server.py:158`、`server.py:202`、`lambda_handler.py:386`、`lambda_handler.py:457`。`test_reply_to_an_id_that_is_not_pending_is_404`、`test_reply_is_judged_like_the_server`、`test_reply_to_an_unknown_session_is_not_found` |
| 答え（期限切れ） | 期限切れの承認への答えは、`timed_out` の答えに替えてターンを再開し、409 と `{"observation": "timed_out"}` を返す（再開したターンの Event は返さない。もう一度答えない）。質問は期限を理由に断らない。期限は `DAK_APPROVAL_TIMEOUT_SECONDS` | 同じに再開し、結果（`succeeded` か `waiting`。`output` も付く）に `"observation": "timed_out"` を足す。質問は期限を理由に断らない。期限の値も同じ | `server.py:212`、`server.py:224`、`lambda_handler.py:393`、`lambda_handler.py:475`、`approvals.py:139`。`test_expired_approval_is_answered_timed_out_and_the_job_says_so`、`tests/integration/test_approvals.py` の `test_timed_out_pending_returns_observation` |
| 同時の答え | セッションごとの錠（プロセスの中だけ）で 1 本ずつにする。2 本目は待ってから判定されるので、同じ id なら 404 | セッションの錠（`DAK_TABLE`）が取れなければ待たずに `session_busy`。答えだけでなく、どのターンも同じ錠 | `server.py:146`、`server.py:197`、`lambda_handler.py:406`、`lambda_handler.py:447`。`test_held_lock_refuses_a_second_turn_without_calling_the_llm` |
| 結果の形 | `/run` は ADK の Event の JSON の配列（キーは camelCase）、`/run_sse` は 1 つの Event を 1 行の `data:` で送る。答えの応答も `/run` と同じ配列。`status` や `output` のキーは無く、最終応答の文と保留は、呼び出し元が Event と `GET /approvals` から読む | `{"status", …}` の JSON 1 つ。`status` は `succeeded`・`waiting`・`failed`。`failed` には `output` が無く `error` が付く（下の「エラーの値」）。ほかの 2 つに付く `output` は最終応答の文（`attempt_answer` で終わったならその `answer`）。セッションがあれば `session_id`、止まっていれば `pending` が付く。ストリームは `{"event": <Event>}` の行（`/run_sse` の `data:` と同じ形）のあと、最後の行がこの結果 | `server.py:218`、`server.py:226`、`lambda_handler.py:109`、`lambda_handler.py:119`、`lambda_handler.py:358`、`lambda_handler.py:472`、`lambda_handler.py:492`。`test_reply_is_returned_as_output`、`test_attempt_answer_is_returned_as_output`、`test_stream_writes_events_while_the_turn_runs_then_the_result` |
| 非同期のジョブ | 無い（`/run` は応答が返るまで接続を持つ） | `job_id` を付けると結果を `DAK_TABLE` に残し、`{"op": "get", "job_id"}` で読める。`status` は `running`・`succeeded`・`waiting`・`failed`・`timed_out`（Lambda のタイムアウトを過ぎた `running`）・`not_found`。同じ `job_id` の 2 回目は `job_exists`、`stream` との併用は `invalid_event` | `lambda_handler.py:139`、`lambda_handler.py:161`、`lambda_handler.py:178`、`lambda_handler.py:230`、`lambda_handler.py:487`。`test_job_result_is_polled_with_get`、`test_same_job_id_twice_does_not_call_the_llm_again`、`test_running_job_past_its_deadline_is_timed_out`、`test_unknown_job_is_not_found` |
| エラーの値 | HTTP の状態で返す。400（DAK が所有するキー、`/run`・`/run_sse` の `new_message` の `fileData`）、404（無いセッション、保留に無い id）、409（期限切れの承認への答え。ADK のセッションのルートも、既にある `session_id` で作ると 409 を返す）、422（本文の形が違う）。答えの中で呼ぶ `/run` が 200 でなければ、その状態と本文をそのまま返す。ターンの中の例外は、状態と本文は ADK のアプリの既定のまま（500、`Internal Server Error`）で、`server.py` は `X-DAK-Trace-Id` を付けるだけ | 呼び出しは成功で返り、結果が `{"status": "failed", "error": …}`。`error` は `invalid_event`・`session_busy`・`not_found`・`table_not_configured`・`job_exists`・`output_too_large`・`event_too_large` か、それ以外は例外のクラス名（例外の本文は返さず、ログにも出さない）。`handler` の外に出た例外は Lambda の関数エラーになり、`errorType` がクラス名 | `server.py:131`、`server.py:134`、`server.py:158`、`server.py:202`、`server.py:222`、`server.py:225`、`server.py:302`、`lambda_handler.py:141`、`lambda_handler.py:144`、`lambda_handler.py:183`、`lambda_handler.py:230`、`lambda_handler.py:288`、`lambda_handler.py:289`、`lambda_handler.py:386`、`lambda_handler.py:449`、`lambda_runtime.py:82`。`test_run_refuses_a_file_uri`、`test_trace_id_header_on_a_500`、`test_invalid_event_does_not_call_the_llm`、`test_failed_turn_and_oversized_output_are_recorded`、`test_an_attachment_too_large_for_the_session_table_is_named`、`test_handler_exception_is_posted_to_error_with_the_class_only` |
| トレース | `traceparent`（と `tracestate`）ヘッダがあれば、要求の span をその子にする。応答はヘッダ `X-DAK-Trace-Id` で `trace_id` を返す（扱いは `overview.md` の「Following a request from the caller」） | event の `traceparent`（`tracestate` の項目は無い）があれば、そのターンの `dak.request` の span をその子にする。結果の JSON とストリームの最後の行（断った呼び出しも）に `trace_id` が入り、`op: get` はジョブを始めた呼び出しの `trace_id` を返す（`op: get` は span を開かない。無いジョブには付かない）。読めない `traceparent` は断らず、DAK の ID で続ける。記録の扱いは Docker の列と同じ `overview.md` の節 | `server.py:282`、`server.py:290`、`lambda_handler.py:194`、`lambda_handler.py:209`、`lambda_handler.py:489`、`lambda_handler.py:153`。`test_run_and_a2a_join_the_callers_trace`、`test_trace_id_header`、`test_traceparent_is_the_parent_of_the_turn`、`test_missing_or_broken_traceparent_gets_a_new_id`、`test_stream_last_line_has_the_trace_id`、`test_job_keeps_its_trace_id`、`test_unsampled_flag_reaches_the_sink`、`test_caller_cannot_change_the_rate` |

### 呼び出し元との契約

呼び出し元のアプリが Lambda の DAK を呼ぶアダプタは、この節だけを見て書けるようにする。値と名前は `agent/dak_agent/lambda_handler.py`・`lambda_runtime.py` が正で、形は単体テスト（`agent/tests/test_lambda_handler.py`・`test_lambda_runtime.py`）が確かめる。行の形を変えるときは PBI を立て、呼び出し元のアダプタと一緒に変える。

#### 1. 呼び出し方式

| 方式 | 要求 | 応答 |
|---|---|---|
| ストリーム（推奨） | `InvokeWithResponseStream`、本文に `"stream": true` | NDJSON（1 行 1 JSON）。生成の途中から `{"event": …}` の行が届き、最後の行が結果（下の 3） |
| 同期 | `Invoke`（`RequestResponse`）、`stream` なし | 結果の JSON 1 つ |
| 非同期 + ポーリング | `Invoke`（`Event`）に `job_id`、のち同期 `Invoke` で `{"op": "get", "job_id"}` | 上の「ジョブ」 |

- `stream` は `true` / `false` / 省略で送る。`false` と省略（と `null`）は同期と同じ。真偽値でない値（`0` を含む）と、`job_id` との併用は `invalid_event` の 1 行だけ（Event 呼び出しは応答が捨てられるので、流す意味が無い）
- 入口は、Python の標準ランタイムの代わりに Runtime API を標準ライブラリで叩くループ（`lambda_runtime.py`。応答のストリーミングに要る）。Lambda の外では、イメージの実行環境のエミュレータの下で動く

#### 2. 要求の形

| キー | 形 | |
|---|---|---|
| `message` | 文字列 | 利用者の発話。`op: reply` 以外では必須 |
| `parts` | genai の Part の JSON の配列（省略可） | 添付。`message` の後ろに足す。各要素は `{"text": …}` か `{"inlineData": {"mimeType", "data": <base64>}}` のどちらか 1 つだけ。ほか（`fileData`・関数の呼び出し・両方を持つもの・`data` か `mimeType` の無いもの）は `invalid_event` |
| `state_delta` | `dak:` キーの辞書（省略可） | `call_config.md` の呼び出しごとの指定。承認の事前設定（`owned_state_keys`）は `invalid_event` |
| `mcp_servers` | `[{"url", "type"?, "headers"?}]`（省略可） | 呼び出し元の MCP サーバ（下の 4）。`type` は `http`（既定）か `sse`、`headers` は `{"Authorization": "<表示できる ASCII の文字列>"}` だけ。`dak:tools` を `{"mcp_servers": …}` にするので、そのターンで使えるのは呼び出し元のサーバのツールだけ（組み込みのツールや名前の絞り込みとは一緒に使えない。`state_delta` の `dak:tools` と一緒に送ると `invalid_event`） |
| `session_id` / `user_id` | 文字列（省略可） | ターンをまたぐ（上の「セッション」）。`user_id` の既定は `lambda` |
| `job_id` | 文字列（省略可） | 非同期のジョブ（上の「ジョブ」）。`stream` とは併用できない |
| `stream` | 真偽値（省略可） | 上の 1 |
| `traceparent` | W3C Trace Context の文字列（省略可） | 呼び出し元の span。DAK の記録がそのトレースの続きになる。読めない値は断らずに無視する。sampled の印と baggage の扱い・守れないことは `overview.md` の「Following a request from the caller」 |

確認と質問への答えは `{"op": "reply", "session_id", "approval_id", …}`（上の「セッション」の「答え」）。答えにも `stream`・`mcp_servers`・`job_id` を付けられる（`mcp_servers` を付けると、再開したターンの `dak:tools` はそのサーバに替わる）。答えの `state_delta` は読まない（再開したターンはセッションの値のまま）。`parts` は質問への答えにだけ付けられ、承認への答えに付けると `invalid_event`（ADK は承認の答えと文を同じメッセージに置けない）。

大きさの上限は Lambda の要求の上限（同期・ストリームは 6 MB、Event は 1 MB）。`session_id` 付きでは、ターンのイベント（利用者の発話と添付を含む）が DynamoDB の 1 件（約 400 KB）に入らないと `event_too_large` で止まる。ターンの途中のイベントで起きることもあり、それまでにしたこと（ツールの実行など）は戻らない。

#### 3. ストリームの行と終わりの形

- 途中の行: `{"event": <ADK の Event>}`。Docker の DAK の `/run_sse` の `data` と同じ（`model_dump(mode="json", by_alias=True, exclude_none=True)`、キーは camelCase）。部分の文は `"partial": true` で届き、そのあとにまとめた文の Event が `"partial"` なしで届く。ツールの呼び出しと結果は `content.parts` の `functionCall` / `functionResponse`
- 最後の行: 同期の結果と同じ JSON 1 つ。`status` で見分ける。どの `status` にも `trace_id`（32 桁の 16 進。`traceparent` を送ったならその ID）が付く

| `status` | ほかのキー | |
|---|---|---|
| `succeeded` | `output`、`session_id`? | ターンが終わった。`output` は最終応答の文（`attempt_answer` で終わったならその `answer`）。上限や許可外の MCP などの DAK のエラー JSON も `output` に入る（例: `mcp_server_not_allowed`） |
| `waiting` | `session_id`、`output`、`pending` | 確認の要るツールか `ask_question` で止まった。`pending` の各項目は `id`・`kind`（`approval` / `question`）・`tool_name`・`status`（`pending` / `timed_out`）・`session_id`・`requested_at` と、承認なら `tool_args`・`hint`、質問なら `questions`・`context`。`id` を `op: reply` の `approval_id` に入れて答える。確認を求めるのは組み込みのツール（`plan_exit` など）で、呼び出し元の MCP のツールは確認を求めない |
| `failed` | `error` | 下の値のどれか |

期限切れの承認に答えて再開したターンは、`succeeded` でも `waiting` でも `"observation": "timed_out"` が付く。

`error` の値: `invalid_event`（要求の形が違う。LLM を呼ばない）、`session_busy`（同じセッションのターンが実行中）、`not_found`（答えたセッションか `approval_id` が無い）、`table_not_configured`（`DAK_TABLE` が無い）、`job_exists`、`output_too_large`、`event_too_large`、それ以外は例外のクラス名（本文はログにも結果にも出さない）。

`{"status": …}` の行が無いままストリームが終わったら（Lambda のタイムアウト、接続の切断）、そのターンは失敗とみなす。`session_id` 付きなら、錠は Lambda の残り時間を過ぎれば外れる。

#### 4. 呼び出し元の MCP サーバ

呼び出し元の道具（ファイルの読み書きなど）は、呼び出し元が持つ MCP サーバとして渡す。DAK が MCP のクライアントになり、そのターンの中でつなぐ。

- 経路: Lambda は VPC に入れないので、届く先は**外から HTTPS で届く MCP サーバ**に限る。トランスポートは Streamable HTTP（`type: "sse"` なら SSE）。DAK は HTTP のリダイレクトをたどらない
- 認可: トークンは `headers` の `Authorization`（例: `Bearer <トークン>`）で送る。URL のクエリに載せない（MCP の認可の仕様）。ヘッダはそのターンの間だけ持ち、セッションの state・DynamoDB・ログ・結果のどれにも残さない。ターンが終わると、そのサーバへの接続も閉じる。だから `session_id` で続けるターンも、答え（`op: reply`）も、呼び出しごとに `mcp_servers` を付け直す（付けないと、前のターンで選んだサーバにヘッダなしでつなぐ）。トークンの発行と失効は呼び出し元が持つ（DAK は OAuth の取得の流れを持たない）
- 運用者の許可: 関数の `DAK_ALLOWED_MCP_URLS`（テンプレートのパラメータ `AllowedMcpUrls`、既定は空 = どれも許さない）にある URL だけ。`/` で終わる項目は前方一致で、スキーム・ホスト・ポートが同じで、パスがその項目で始まる URL を許す（例: `https://caller.example/mcp/` は `https://caller.example/mcp/<タスク>` を許す）。1 つでも許可外なら LLM を呼ばずに終わり、`output` に `mcp_server_not_allowed` が入る（`call_config.md`）
- ツール: 許可した呼び出し元のサーバのツールは確認待ちなしで動く。サーバの側で利用者の確認を待つあいだも Lambda は動き続けて課金される（1 ターンの上限は 840 秒、`DAK_MAX_TURN_SECONDS`）
- 届かないとき: そのサーバのツールを外してターンを続け、モデルにも届かないことを伝える（`call_config.md` の「呼び出し元の MCP が落ちているとき」）

#### 5. 呼び出し元のロールを許可する

- DAK の側: テンプレートのパラメータ `CallerRoleArn`（と省略可の `SecondCallerRoleArn`）に呼び出し元の実行ロールの ARN を渡す。そのロールにだけ `AWS::Lambda::Permission`（`lambda:InvokeFunction`）が付く
- 呼び出し元の側: そのロールの方針に、DAK の関数の ARN への `lambda:InvokeFunction` を足す。`InvokeWithResponseStream` も同じ操作で許可される（別の操作名は無い）
- 鍵は作らない。DAK はモデルを実行ロールで呼び、呼び出し元は IAM の署名で呼ぶ

#### 6. 例

ストリームの 1 ターン（行は省略して載せる）:

```json
{"message": "README の要点を 3 行で", "stream": true, "session_id": "s-1",
 "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
 "mcp_servers": [{"url": "https://caller.example/mcp/task-1", "headers": {"Authorization": "Bearer <トークン>"}}]}
```

```text
{"event": {"author": "dak_agent", "partial": true, "content": {"role": "model", "parts": [{"text": "README を読みます"}]}, …}}
{"event": {"author": "dak_agent", "content": {"role": "model", "parts": [{"functionCall": {"id": "c-1", "name": "read_file", "args": {"path": "README.md"}}}]}, …}}
{"event": {"author": "dak_agent", "content": {"role": "user", "parts": [{"functionResponse": {"id": "c-1", "name": "read_file", "response": {…}}}]}, …}}
{"event": {"author": "dak_agent", "content": {"role": "model", "parts": [{"text": "1. …\n2. …\n3. …"}]}, …}}
{"status": "succeeded", "session_id": "s-1", "output": "1. …\n2. …\n3. …", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"}
```

確認で止まって答えで再開する 2 回の呼び出し:

```text
→ {"message": "plans/tidy.md の計画で進めてよいか確かめて", "stream": true, "session_id": "s-2", "state_delta": {"dak:tools": ["plan_exit"]}}
← …{"event": …} の行…
← {"status": "waiting", "session_id": "s-2", "output": "", "pending": [{"id": "adk-…", "kind": "approval", "tool_name": "plan_exit", "tool_args": {"plan_path": "plans/tidy.md"}, "hint": "…", "status": "pending", "session_id": "s-2", "requested_at": 1792500000.0}], "trace_id": "0af7651916cd43dd8448eb211c80319c"}

→ {"op": "reply", "session_id": "s-2", "approval_id": "adk-…", "mode": "once", "stream": true}
← …{"event": …} の行…
← {"status": "succeeded", "session_id": "s-2", "output": "計画が承認されました", "trace_id": "b7ad6b7169203331a5bf0f3c1e2d4a90"}
```

質問（`kind: "question"`）なら答えは `{"op": "reply", "session_id", "approval_id", "answer": "<文>", "parts"?: […]}`。

### dev への配置の承認

dev への配置（`sam deploy`・変更セットの実行）は費用がかかるので、承認は PBI を Ready にするときに上限額（USD）を添えて PBI の `## 回答` で 1 回だけ取り、Task の手順 1 では聞き直さない。上限を超える見込みになったら、配置の前に止めて PBI で聞き直す。詳しくは `deploy/aws/README.md` の「Build and deploy」。

### dev での実機の確認（2026-10-16）

`deploy/aws/` の 2 つのテンプレートを、東京の dev に配置して確かめた。`agent/Dockerfile.lambda` の arm64 イメージ（ECR 上で 337 MB）、メモリ 1,536 MB、モデルは us-east-1 の Claude Haiku 4.5（`bedrock/converse/us.anthropic.claude-haiku-4-5-20251001-v1:0`、IAM ロールで呼ぶ）。呼び出し元は `dev-caller.yaml` の `CallerRole` と `CallerFunction`。確かめたあと、両方のスタックと ECR の画像、呼び出し元のログを消した。各数値は 1 回の測定で、ばらつきは見ていない。

| 確かめたこと | 結果 |
|---|---|
| IAM の許可と拒否 | `CallerRole` の `Invoke` は 200。`ProbeRole`（呼び出しの権限なし）は `AccessDeniedException`。`CallerFunction`（別の Lambda）から `Event` で起動して `op: get` でポーリングし、結果を受け取れた |
| 出力スキーマ | 架空の要約の依頼（`dak:instruction` / `dak:output_schema` / `dak:tools: []`）で、スキーマに合う JSON（`summary` と `keywords`）が返った。**ただし `minItems` / `maxItems` を付けたスキーマは、3 回とも `{"status": "failed", "error": "BadRequestError"}`（Bedrock の構造化出力が配列の個数の制約を受け付けないためと推測。未確認）。外すと通った** |
| 出力上限 | `dak:max_output_tokens: 20` の呼び出しは `status: succeeded` で、`output` に `{"error": "output_schema_validation_failed", "attempts": 3, "issues": [{"message": "invalid JSON: …"}], "last_response": "<途中で切れた JSON>"}` が入った。切れたことは分かるが、出力上限に達したという理由は返らない |
| 60 秒を超えるターン | 約 8,000 トークンの長文を `CallerFunction` 経由（Event + 5 秒間隔のポーリング）で求め、74 秒（`CallerFunction` の Duration 72 秒、DAK の Duration 68 秒）で `succeeded`（8,111 字）。DAK の `START` は 1 回で、再試行は起きていない |
| コールドスタート（3 回） | Init 0.21 / 0.20 / 0.31 秒（ハンドラが `dak_agent.agent` を最初の呼び出しで読むため）。最初の呼び出しの Duration は 35.2 / 15.2 / 15.2 秒（呼び出し側 36.6 / 16.5 / 16.6 秒） |
| ウォーム（3 回） | Duration 4.97 / 4.67 / 4.71 秒（呼び出し側 5.8 / 5.5 / 5.5 秒）。同じ要約の依頼で、モデルの時間を含む |
| ログ | 関数と `CallerFunction` の CloudWatch Logs の全件（約 720 行）を取り出して検索し、依頼文・出力・`state_delta` の値・認証情報は 0 件。出るのは START / END / REPORT、ライブラリの警告（MCP に届かない、Google の認証の警告）と、失敗した呼び出しの例外の記録 |
| 鍵 | `grep -rniE 'api_key\|secret\|AKIA' deploy/aws/ agent/Dockerfile.lambda` は何も出さない |

最初のコールドスタートが長い（35 秒）のは、新しい実行環境でイメージを初めて読んだためと推測している（未確認）。2 回目以降の 15 秒の内訳（依存の読み込み、MCP への接続待ち）は未計測。

### dev でのセッションの確認（2026-10-19）

`session_id` でターンをまたぐ部分（上の「セッション」）を、上の「dev での実機の確認」と同じ形（東京の dev、`agent/Dockerfile.lambda` の arm64 イメージ、Claude Haiku 4.5）で確かめた。実行ロールの表への操作に `Query`（セッションの読み出し）と `DeleteItem`（錠の解放）を足した。呼び出しは同期 `Invoke` で、`CallerRoleArn` に指定した開発者の主体から直接送った（IAM の許可と拒否は「dev での実機の確認」で確かめたので、`dev-caller.yaml` は配置していない）。確かめたあと、スタックと ECR の画像を消した。各数値は 1 回の測定。

| 確かめたこと | 結果 |
|---|---|
| 2 ターンの会話 | 同じ `session_id` で、1 ターン目に架空の名前を伝え、2 ターン目に名前を聞くと、その名前を答えた（`succeeded`。呼び出し側の時間は、コールドスタートを含む 1 ターン目が 33.7 秒、2 ターン目が 6.7 秒） |
| 承認 | `dak:tools: ["plan_exit"]`（確認の要る組み込みツール）で `{"status": "waiting", "pending": [{"kind": "approval", "tool_name": "plan_exit", …}]}` が返り、`op: reply` の `mode: once` でツールが動いて `succeeded` |
| 質問 | `ask_question` は Enforcer Mode（`ENABLE_ENFORCER_MODE=true`）のときだけ組み込みツールに入る。テンプレートの既定では、`dak:tools` に名前を書いてもツールが無い（モデルは質問を文で書いて `succeeded` で終わった）。dev の関数の環境変数に一時的に足すと、`{"status": "waiting", "pending": [{"kind": "question", …}]}` → `op: reply` の `answer` → `succeeded` で、答えを踏まえて続いた。ただし Enforcer Mode の答えは `attempt_answer` の呼び出しで返るので、`output` は `""` |
| 表の項目 | `aws dynamodb scan` で、セッションの項目（`S#…` の `META` とイベント）は `expires_at` が 7 日後、ジョブは 1 日後。`expires_at` の無い項目は 0 件 |

### dev での質問と答えの確認（2026-10-20）

上の「質問と答え」を、「dev でのセッションの確認」と同じ形（東京の dev、`agent/Dockerfile.lambda` の arm64 イメージ、Claude Haiku 4.5、同期 `Invoke` を `CallerRoleArn` に指定した開発者の主体から）で、`EnforcerMode=true` で配置して確かめた。確かめたあと、スタックと ECR の画像を消した。各数値は 1 回の測定。

| 確かめたこと | 結果 |
|---|---|
| 質問 → 答え | `dak:tools: ["ask_question", "attempt_answer"]` と質問させる指示で `{"status": "waiting", "output": "", "pending": [{"kind": "question", …}]}`（コールドスタートを含めて 22.7 秒）。`op: reply` の `answer` で再開し、`succeeded` の `output` に答えの文が入った（6.9 秒）。表のイベントでは、答えは `attempt_answer` の呼び出しから来ていた |
| ジョブ | `job_id` 付きの `Event` で `dak:tools: ["attempt_answer"]` の 1 ターン。`op: get` は `{"status": "succeeded", "output": "Paris"}` |

質問の呼び出しには `job_id` も付けていた。そのジョブは、`job_id` を付けない `op: reply` で答えた後も `op: get` が `waiting` のまま（上の「答え」）。

### dev でのストリームの確認（2026-11-22）

上の「呼び出し元との契約」のストリーム（`InvokeWithResponseStream`）・確認の再開・同期・Event + `op: get` を、dev に常設のスタックの関数（東京、arm64、Claude Haiku 5.5、`EnforcerMode=false`）で確かめた。関数のイメージは `v0.111.2` のコードから作ったもの。dev のスタックが許可した呼び出し元のロール（`SecondCallerRoleArn`）から `InvokeWithResponseStream` / `Invoke` を送った。各数値は 1 回の測定で、時間は呼び出し側で測り（呼び出しの開始から、行が届くまで）、小数 1 桁に丸めた。

| 確かめたこと | 結果 |
|---|---|
| ストリームの到着（簡単な 1 問） | コールドスタート（イメージ更新直後）: 最初の `{"event": …}` の行が 27.5 秒、最後の `succeeded` の行が 28.8 秒に届いた（差 1.3 秒、全 5 行）。ウォーム（2 回目）: 3.3 秒と 3.9 秒（差 0.6 秒、全 4 行）。どちらも最初の行は最後の行より前に届き、最後の行は `{"status": "succeeded"}` |
| 確認 → 答え | `dak:tools: ["plan_exit"]` と `session_id` で、最後の行が `{"status": "waiting", "pending": [{"kind": "approval", "tool_name": "plan_exit", …}]}`（全 11 行、4.3 秒）。`op: reply` の `mode: once` と `stream` で、最後の行が `succeeded`（全 23 行、4.1 秒）。ツールを呼ばせる指示にしないと、モデルは呼ばずに `succeeded` で終わった（1 回） |
| 質問（`ask_question`） | この関数は `EnforcerMode=false` なので `ask_question` が組み込みツールに無い。`dak:tools: ["ask_question"]` で質問させても、モデルは質問を文で書いて `succeeded` で終わった（`waiting` にならない）。質問の `waiting` と `reply` は上の「dev での質問と答えの確認」で確かめたが、そこは同期の `Invoke` で、ストリームでの質問は dev では確かめていない |
| 同期 | `Invoke` に `stream` なしで、結果の JSON 1 つ（`status: succeeded`、3.9 秒） |
| Event + `op: get` | `job_id` 付きの `Event` は 202。4 秒後の最初の同期の `op: get` で `succeeded` と `output` が返った |

### S2: Bedrock AgentCore Runtime（v2、東京対応）

- A2A または HTTP のプロトコルで配置する。呼び出し元は SigV4 で `InvokeAgentRuntime` を呼ぶ。セッションは microVM に固定され、長時間の実行もストリーミングも扱える。
- 利点: LLM の応答待ちの間は CPU が課金されない。A2A の task をそのまま使えるので、憲章の「標準プロトコルで結合」に合う。
- 欠点: AWS 固有の実行環境になる。アイドルのセッションは回収される（回収までの時間は `idleRuntimeSessionTimeout` で設定する。下の実測では 120 秒にした）。

### S2 の実測（2026-10-08）

`agent/Dockerfile` のイメージに、AgentCore Runtime の HTTP の入口（`0.0.0.0:8080` の `GET /ping` と `POST /invocations`。`/invocations` は DAK の `/run`、`"stream": true` なら `/run_sse` に流す）を足した dev 用イメージを、東京の AgentCore Runtime に HTTP プロトコルで配置した。入口は書き捨てで、リポジトリには入れていない。
モデルは呼ばず、コンテナの中の OpenAI 互換の偽のサーバが答えた（指示で遅延を指定できる。ストリーミングでは 5 秒ごとに部分を返す）。MCP サーバは置かず、セッションはコンテナの `/tmp` の SQLite。アイドルの回収は `idleRuntimeSessionTimeout=120` に設定した。各数値は 1 回の測定で、ばらつきは見ていない。時間は呼び出し側（AWS CLI）で測ったので、CLI の起動の約 1 秒を含む。

| 確かめたこと | 結果 |
|---|---|
| アーキテクチャ | ARM64 のコンテナが必須（[HTTP プロトコルの契約](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html)）。arm64 のマシンで `agent/Dockerfile` をそのままビルドして動いた。x86_64 のマシンでは `docker buildx build --platform linux/arm64` でのクロスビルドが要るはずだが、試していない |
| 配置 | イメージ（下の「イメージの大きさ」の計測より前の依存、ECR 上で 360 MB）を指定して `create-agent-runtime` から READY まで 3.9 秒 |
| 1 ターンの実行 | 成功。`InvokeAgentRuntime` が DAK の応答を返した |
| コールドスタート | 作った直後の最初の呼び出しが 30.2 秒。うち約 14 秒は応答したプロセスが起動する前（CLI の起動の約 1 秒を含む。残りは microVM とイメージの起動と見られる）、6.1 秒が DAK の読み込み、9.8 秒が最初のターン。別のセッションの最初の呼び出しは 10.5 秒で、応答したプロセスは呼び出しの前から動いていた（AWS が前もって起動していたと見られるが、仕組みは確かめていない）。同じセッションの 2 回目は 1.5 秒（DAK の処理は 0.04 秒）。どのプロセスでも最初のターンだけが 7.6〜9.8 秒かかった（原因は未確認。S1 でも初回が遅かったが、モデルも条件も違うので比べていない） |
| セッションの分離 | 2 つのセッション ID に、別のプロセス（DAK の読み込み時間と起動からの時間が違う）が応答した。ほかのセッションの会話が見えないことは試していない（入口は AgentCore のセッション ID を DAK のセッション ID に使うので、同じプロセスでも分かれる） |
| 30 秒を超えるターン（同期） | 45 秒のターンが 47.4 秒、120 秒のターンが 122.1 秒で、JSON の応答を受け取れた。API Gateway を挟まない `InvokeAgentRuntime` は 30 秒に縛られない（同期の上限は 15 分） |
| 30 秒を超えるターン（ストリーミング） | `"stream": true` で、45 秒のターンが 48.7 秒、120 秒のターンが 121.1 秒。応答は部分（`partial: true`）のイベントの列で返った。偽のサーバは 5 秒ごとに部分を出すが、届いた時刻は測っていない（ストリーミングの上限は 60 分） |
| アイドルの回収 | 150 秒あけて同じセッション ID で呼ぶと、前とは別の、前もって起動していたプロセスが答えた（9.1 秒。ほとんどは最初のターンの 7.6 秒）。前のプロセスの `/tmp` のセッションは引き継がれないと見られる（会話の履歴が残るかは試していない）。呼び出しごとのセッションで動かす方針（§3 共通）なら影響しない |
| SigV4 の呼び出し | `bedrock-agentcore:InvokeAgentRuntime` を持つロールは成功、持たないロールは AccessDeniedException（どちらも同じマシンから）。別の Lambda からの呼び出しは未実施（実行環境を Lambda に決めたので確かめない） |
| 後片付け | `delete-agent-runtime` でランタイムとワークロード ID が消えた。ECR の画像も消した。前からあった ECR のリポジトリと実行ロールは消していない。この作業で作られたサービスにリンクされたロール（下）は残る |
| 費用 | 未計測（実行環境を Lambda に決めたので測らない。要るときは Cost Explorer で見る）。§4 の S1 は x86 の単価で見積もっていて、実際（arm64）より約 2 割高め |

配置する側の権限で、実機で初めて分かったこと:

- 名前で絞った権限だけではランタイムを作れない。作成の中で作られる既定のエンドポイント（`CreateAgentRuntimeEndpoint`）とワークロード ID（`CreateWorkloadIdentity`）が、名前の決まる前の `runtime/*`・`workload-identity/*` に対して、呼び出し側の権限で評価される。dev では、`CreateAgentRuntimeEndpoint` を `runtime/*` に、`CreateWorkloadIdentity` を `workload-identity/*` に、`GetAgentRuntime` と `DeleteAgentRuntime` を `runtime/*` に許した。使う・変える操作は `dak_dev_*` のまま
- アカウントで最初のランタイムを作るとき、サービスにリンクされたロール `AWSServiceRoleForBedrockAgentCoreRuntimeIdentity` が作られる（`iam:CreateServiceLinkedRole` が要る。一度作れば残る）
- `DeleteAgentRuntime` の中のワークロード ID の削除（`DeleteWorkloadIdentity`）も、呼び出し側の名前で CloudTrail に記録された。名前で絞った削除の権限では、ほかの名前で作ったランタイムのワークロード ID は消せない見込み（試していない。`DeleteWorkloadIdentity` は広げないと決めた）

### イメージの大きさ（2026-10-08）

`agent/Dockerfile` を、arm64 の使い捨てのビルド環境（Docker 28、BuildKit）でそのままビルドした値。ECR には送っていない（圧縮サイズは `docker save | gzip -9` で見積もった）。イメージとレイヤの MB・GB は 10 進（1 GB = 10^9 バイト）。パッケージごとの値は `du -sm` の MiB（切り上げ）。

| 項目 | 値 | AgentCore Runtime（2 GB）に対して | Lambda（10 GB）に対して |
|---|---:|---:|---:|
| 非圧縮（`docker image inspect` の Size） | 767 MB | 38%（残り 1.2 GB） | 8% |
| 圧縮（`docker save \| gzip -9`） | 253 MB | 13% | 3% |

上限を非圧縮と圧縮のどちらで数えるかは確かめていない。どちらで数えても収まる。
この見積もりを ECR 上の値と突き合わせてはいない。参考までに、「S2 の実測」で別のイメージ（下の 1.54 GB のもの）を ECR に送ったときは 360 MB だった。中身が違うので、見積もりの確かさを示す値ではない。
レイヤの内訳は、土台の `python:3.12-slim` が 145 MB、`gcc` と `python3-dev` が 255 MB、依存（`uv sync`）が 318 MB、uv 本体が 45 MB。

削れる見込みがあるもの:

| 対象 | 大きさ | 理由 |
|---|---:|---|
| `gcc` と `python3-dev` のレイヤ | 255 MB | 実行には要らない。マルチステージにすれば実行用のイメージから外せる（arm64 の wheel が無い依存が残っていないかは未確認） |
| uv 本体（`/bin/uv`） | 45 MB | 実行時は venv を直接起動すれば要らない |
| `solders`（`solana` は 2 MB 未満で、上位 30 件に入らなかった） | 24 MB | 読み込むのは `agent/dak_agent/wallets/solana_wallet.py` だけ（`decorators.py` 経由でも読まれる）。読み込みは `ImportError` を受けるので、外しても既定のモック（`SOLANA_USE_MOCK=true`）では動き、実チェーンを使うときだけ失敗する |
| `psycopg2_binary.libs` | 16 MB | `agent/dak_agent` から読み込まれていない（セッションは `asyncpg`）。DB を置かない構成（§3 共通）なら外せる見込み |
| `pytest` など dev の依存 | 2 MB 以上 | `uv sync` が dev のグループも入れている。`--no-dev` で外せる |

依存で大きいのは `litellm`（85 MB）、`google`（32 MB）、`botocore`（25 MB）。どれもモデルの呼び出しに要る。`a2a-sdk` は 2 MB 未満で、ADK の A2A の受け口に要る。
ビルドの仕組みで値が変わる点に注意する。「S2 の実測」で、その後の依存の変更より前の `agent/Dockerfile` を BuildKit を使わない別の環境でビルドしたときは、非圧縮が 1.54 GB と出た（依存も違うので、差の全部がビルドの仕組みによるとは言えない。内訳は調べていない。uv のキャッシュ `/root/.cache` がレイヤに残ると増える。上の環境では 5 MB）。本番のビルドでは、配置する環境と同じ仕組みで測り直す。

#### Lambda 用イメージ（2026-10-15）

`agent/Dockerfile.lambda`（公式の `public.ecr.aws/lambda/python:3.12` の 2 段。ビルド段だけ `gcc` と uv を持ち、実行段は依存と `dak_agent/`・`skills/`・`provider_skills/`・`profiles/`・`agent_config.yaml` だけ）を、上と同じ使い捨ての arm64 の環境でビルドした値。
今のイメージには `agent_config.d/` も入る（`agent/Dockerfile.lambda` の `COPY agent_config.d`）。下の値はその前に測ったもの。

| 項目 | 値 | Lambda（10 GB）に対して |
|---|---:|---:|
| 非圧縮（`docker image inspect` の Size） | 986 MB | 10% |
| 圧縮（`docker save \| gzip -1`） | 367 MB | 4% |

- 削ったもの: `gcc`・`python3-dev`・uv 本体・dev の依存・`agent.json`（実行段に入らない）。ただし上の `agent/Dockerfile`（767 MB）より**大きい**。Lambda のベースイメージが `python:3.12-slim` より大きく、依存を `pip install --target` で入れるためと見られる（レイヤの内訳は測っていない）。上限には余裕があるので、削るのは dev の実機の実測でコールドスタートが問題になってからにする
- 読み取り専用: 実行段は `/tmp` 以外に書かない（`PYTHONDONTWRITEBYTECODE=1`）。統合テストは `read_only: true` + `tmpfs: /tmp` で動かす
- 鍵: `env` に `api_key`・`secret`・`AKIA`・`token` を含む行は 0 件。`dak_agent/` と `agent_config.yaml` に `AKIA…` の形も 0 件（`ls -R` の名前の一致は、依存のモジュール名）

### 参考: 常時稼働（Fargate）

0.5 vCPU / 1 GB を 1 台置くだけで月約 22 USD（東京）。ALB（月約 18 USD〜）と DB を加えると、月 60 USD 前後になる。小さな呼び出し元の予算の目安（月 5〜10 USD）に収まらない。

## 4. 費用の概算

### 単価（GPT-5.6 Luna、Bedrock、Standard、入力 272K 以下、USD / 100 万トークン）

東京（ap-northeast-1）で使える経路は Global CRIS だけ（In-Region と Geo は非対応）。

| 経路 | 入力 | キャッシュ書き込み（30 分） | キャッシュ読み | 出力 |
|---|---:|---:|---:|---:|
| Global CRIS（東京から） | 0.20 | 0.25 | 0.02 | 1.20 |
| Geo / In-Region（米国） | 0.22 | 0.275 | 0.022 | 1.32 |

- プロンプトキャッシュは Responses API でだけ効く（Converse では効かない）。推論トークンは出力として課金される。Priority / Flex / Batch の層は無い。
- 出典: [モデルカード](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-56-luna.html)、[AgentCore 料金](https://aws.amazon.com/bedrock/agentcore/pricing/)、[Lambda 料金](https://aws.amazon.com/lambda/pricing/)

### 1 回あたりのトークン（仮定と実測）

実測は下の「実用途の実測」の DAK の 3 回の平均（Claude Haiku 5.5。Luna ではないので、推論トークンの量はモデルで変わりうる）。

| | 入力（仮定） | 出力（推論を含む、仮定） | 入力（実測） | 出力（実測、うち推論） | 根拠 |
|---|---:|---:|---:|---:|---|
| 指示（手順 + 例） | 約 4.5k | — | 約 3.4k | — | 例を含む長めの指示を仮定（前の見積もりの値を据え置き）。実測は例の文書 17 項目を含む指示 |
| 文書（15〜25 項目の JSON） | 約 4k | 約 4k | — | 約 1.8k（推論を除く） | 項目の数に比例すると仮定。実測は 18〜20 項目 |
| G | 5k | 6k | 3.4k | 3.8k（2.0k） | 検査に落ちる確率を 30% とし、落ちたら 1 回作り直す。実測では基準線の 3 回とも 1 回目で通り、DAK でも作り直しは起きなかった |
| E | 10k（半分はキャッシュ） | 5k | 11.6k（2 回の呼び出しの合計、キャッシュ 0） | 4.2k（1.9k） | 修正後の文書を丸ごと返す（保守的な仮定）。実測はツール 1 回 + 最終応答の 2 呼び出し |
| Q | 5.3k | 0.8k | 5.0k | 0.3k（0.1k） | |

### 最小の呼び出しの上乗せ（実 LLM の実測、2026-10-09）

`tests/integration/test_smoke_real_llm.py::test_minimal_overhead_matches_direct_call` で、同じ指示・入力・出力スキーマを、LiteLLM で直接 1 回と、DAK の最小の呼び出し（`dak:instruction` / `dak:output_schema` / `dak:tools: []`）で 1 回呼び、モデルが返した usage を比べた。
モデルは Bedrock の Claude Haiku 4.5（`bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0`、us-east-1）。Luna ではないので、トークンの数は上の単価表にそのまま当てはまらない。2 回測って 2 回とも同じ値だった。
DAK 経由には `dak:max_llm_calls: 1` も付けた。出力スキーマに合わない応答は作り直され、作り直した応答の usage だけが返るので、作り直しが起きれば失敗の応答になって分かるようにした（使ったのは上限だけで、プロンプトは変わらない）。

| | LLM 呼び出し | 入力トークン | 出力トークン |
|---|---:|---:|---:|
| 直接（LiteLLM） | 1 | 169 | 8 |
| DAK の最小の呼び出し | 1 | 185 | 8 |
| 差 | 0 | +16 | 0 |

入力の差 16 は、ADK がどのエージェントの指示にも足す 1 行（§2。fake-LLM での見積もりは 14）の分と見ている（モデルに届いた文面は記録していない）。DAK 経由の LLM 呼び出しは 1 回で、Meta-LLM は呼ばれなかった。
エージェントは統合スタックではなく単独で起動し、MCP サーバは置かなかった（`dak:tools: []` なので使わない）。
回し方は `CLOUD_MODEL_NAME=bedrock/… ./scripts/smoke_cloud_llm.sh`（Ollama なら `./scripts/smoke_local_llm.sh`）。結果は pytest の出力に JSON で出る。

### 実用途の実測（2026-10-26）

§1 の使い方（G / E / Q）を、架空の依頼 3 本（イベント運営の進行表。JSON で 15〜25 項目）で 3 回ずつ、基準線と DAK で呼んだ。

- **モデル**: Anthropic の API の Claude Haiku 5.5（`anthropic/claude-haiku-5-5`。単価は入力 0.10 / 出力 0.50 USD / 100 万トークン）。Luna では測っていないので、Luna 固有の値（4k トークンの生成にかかる時間、API Gateway の 30 秒を超えるか、Responses 経路のキャッシュ）は**未実測**。Haiku 5.5 は既定で推論（adaptive thinking）をするので、出力トークンの半分ほどが推論
- **基準線**: LiteLLM で直接呼ぶ。構造化出力（`response_format` の JSON Schema。ADK が送るのと同じ形）を付け、スキーマに落ちたら 1 回だけエラーを添えて作り直させる。E は自前のツールループ
- **DAK**: `dak:instruction` / `dak:output_schema` / `dak:inspection: {"json_schema": …}`。G と Q は `dak:tools: []`、E は `dak:tools: {"mcp_servers": [呼び出し元の MCP]}`（部屋の空きを返す模擬の MCP サーバ）。DAK は 2026-10-24 時点の main をホストで単独起動した（uvicorn、SQLite のセッション。Lambda ではない）
- **数え方**: どちらも同じ記録用の中継を通して Messages API を呼び、中継が 1 呼び出しごとの usage と時間を数えた（DAK のイベントの usage は、作り直した回の usage を数えないため）。所要は呼び出し元から見た 1 回の時間、「うち LLM」は中継で測った API の時間の合計
- 費用: 18 回で 24 呼び出し、約 0.04 USD

| 操作 | 本 | 方式 | LLM 呼び出し | 入力 | 出力（うち推論） | キャッシュ読み | 所要（秒） | うち LLM（秒） | スキーマに合う |
|---|---:|---|---:|---:|---:|---:|---:|---:|---|
| G | 1 | 基準線 | 1 | 3,425 | 6,302（4,217） | 0 | 26.3 | 25.9 | 1 回目で合う |
| G | 1 | DAK | 1 | 3,445 | 1,870（0） | 0 | 21.7 | 8.2 | 合う |
| G | 2 | 基準線 | 1 | 3,421 | 4,333（2,731） | 0 | 19.2 | 19.2 | 1 回目で合う |
| G | 2 | DAK | 1 | 3,441 | 3,421（1,735） | 0 | 15.4 | 15.2 | 合う |
| G | 3 | 基準線 | 1 | 3,425 | 5,812（3,992） | 0 | 26.1 | 26.1 | 1 回目で合う |
| G | 3 | DAK | 1 | 3,445 | 6,065（4,261） | 0 | 27.2 | 27.1 | 合う |
| E | 1 | 基準線 | 2 | 12,373 | 3,342（993） | 0 | 15.0 | 14.9 | 1 回目で合う |
| E | 1 | DAK | 2 | 12,145 | 3,912（1,537） | 0 | 15.2 | 14.9 | 合う |
| E | 2 | 基準線 | 2 | 11,339 | 3,788（2,016） | 0 | 17.4 | 17.4 | 1 回目で合う |
| E | 2 | DAK | 2 | 11,111 | 4,950（2,757） | 0 | 21.1 | 20.9 | **合わない（そのまま返った）** |
| E | 3 | 基準線 | 2 | 11,757 | 3,713（1,718） | 0 | 15.3 | 15.1 | 1 回目で合う |
| E | 3 | DAK | 2 | 11,529 | 3,809（1,507） | 0 | 16.1 | 15.7 | **合わない（そのまま返った）** |
| Q | 1 | 基準線 | 1 | 5,219 | 129（0） | 0 | 3.1 | 3.1 | 1 回目で合う |
| Q | 1 | DAK | 1 | 5,239 | 118（0） | 0 | 2.6 | 2.5 | 合う |
| Q | 2 | 基準線 | 1 | 4,694 | 405（211） | 0 | 2.7 | 2.7 | 1 回目で合う |
| Q | 2 | DAK | 1 | 4,714 | 330（165） | 0 | 3.0 | 2.9 | 合う |
| Q | 3 | 基準線 | 1 | 4,902 | 475（339） | 0 | 3.4 | 3.4 | 1 回目で合う |
| Q | 3 | DAK | 1 | 4,922 | 339（209） | 0 | 3.8 | 3.7 | 合う |

#### 基準線との差の要因（1 セッション = G 1 回 + E 10 回 + Q 20 回に換算）

| 要因 | 1 回あたりの差（DAK − 基準線、3 回の平均） | 1 セッションの差 | 説明 |
|---|---|---:|---|
| LLM の呼び出し回数 | G 0 / E 0 / Q 0 | 0 回（どちらも 41 回） | 作り直しは 18 回とも起きなかった（基準線も 1 回目で通った）。Meta-LLM も呼ばれない |
| 入力トークン | G +20 / E −228 / Q +20 | −1,860 | G・Q の +20 は ADK がどのエージェントの指示にも足す 1 行（§2、「最小の呼び出しの上乗せ」の +16 と同じもの）。E の −228 は、ツールがあると ADK が構造化出力の指定の代わりに `set_model_response` のツールを足すため（リクエストの形が違う。下の「スキーマ」の行）|
| 出力トークン（推論） | G −1,648 / E +358 / Q −59 | +759 | リクエストの形が同じ G・Q でも両方向にぶれる。モデルの推論の量のばらつきで、DAK が足したものではない（3 回では分けきれない）|
| 出力トークン（推論以外） | G −49 / E +251 / Q −15 | +2,158 | E の +251 は回ごとに +26 / +421 / +307。大きい 2 回は、DAK の応答にスキーマに無い項目（`status`・`warnings` など）が足された回（下の「スキーマ」）で、スキーマに合った 1 回は +26。足された項目が差の大半と見ているが、3 回では確かめきれない |
| キャッシュ読み | すべて 0 | 0 | どちらもキャッシュの印を付けていない（DAK は既定でキャッシュを有効にしない。基準線の LiteLLM も付けない）。指示の 3.4k トークンは毎回同じなので、効かせれば両方とも下がる（§6）|
| 所要時間（LLM 以外） | 1 回 0.1〜0.5 秒。起動後の最初の 1 回だけ 13.5 秒 | — | 最初の 1 回は DAK のプロセスの準備（遅延読み込みなど）。Lambda では Init と最初の呼び出しに当たる（§3 の S1 の実測）|
| スキーマ | E で DAK は 3 回中 2 回、スキーマに合わない応答をそのまま返した | — | ツールと出力スキーマを一緒に使うと、ADK は最終応答を `set_model_response` のツール呼び出しで返させ、API 側でスキーマが強制されない。DAK の検査（`agent/dak_agent/adaptive_agent.py` の `_retry_on_inspection_failure`）はツール呼び出しを含む応答を検査しないので、作り直しも起きない。基準線は API の構造化出力で 3 回とも合った。§5 の 8 で直す |

費用の差は、Haiku 5.5 の実費で 1 セッション +0.0013 USD（+2.8%）、Luna の単価に当てると +0.0031 USD（+3.0%。うち入力 −0.0004、推論 +0.0009、推論以外の出力 +0.0026）。推論以外の出力の差の大半は上の「スキーマ」の行の不具合でスキーマに無い項目が足された回のものと見ている。直した後にこの差が消えるかは未実測。

### 1 セッションあたり（G 1 回 + E 10 回 + Q 20 回）

| 方式 | 見積もり（Luna、仮定のトークン） | 実測（Haiku 5.5 の実費） | 実測のトークンに Luna の単価を当てた値 | 備考 |
|---|---:|---:|---:|---|
| 基準線: LLM を直接呼び、自前で再試行 | 約 0.13 USD（約 19 円） | 0.046 USD | 0.102 USD（約 15 円） | |
| **DAK（§5 の 2・3・5 とプロンプトキャッシュの評価の後）** | **約 0.13 USD（約 19 円）** | **0.047 USD** | **0.105 USD（約 16 円）** | 基準線との差は +2.8%（Haiku 5.5）/ +3.0%（Luna の単価）。LLM の呼び出し回数は同じ。要因は上の「基準線との差の要因」 |
| 今の DAK（参考、最初の見積もり） | 約 0.24〜0.37 USD | — | — | 検査をツールで往復し、ツールの定義を毎回載せた場合。0.37 はキャッシュが効かない場合 |

1 USD = 150 円で換算した。実測の E はツールを使う修正（呼び出し元の MCP を 1 回呼ぶ）なので、見積もりの「ツールを使う修正（オプション）」の分も含む。自前のループで書いた基準線と比べて、呼び出し回数の差は出なかった。
「Luna の単価を当てた値」は Haiku 5.5 のトークン数のままなので参考。Luna での値は未実測。

### 月額（DAK、LLM + 実行環境）

1 セッションあたりの DAK の呼び出しは 31 回（LLM の呼び出しは 41 回）。S1 の実行時間は、1.5 GB のメモリで 1 回平均 8.3 秒とした（「実用途の実測」の DAK の所要の平均 G 21.4 秒、E 17.5 秒、Q 3.1 秒の加重平均。ホストでの値で、Lambda のコールドスタートは含まない）。前の見積もりは 29 秒（G 90 秒、E 60 秒、Q 10 秒の仮定）。
LLM は実測のトークン（DAK、1 セッション 0.105 USD）に Luna の単価を当てた値。括弧内は Haiku 5.5 の実費（1 セッション 0.047 USD）。

| 規模 | セッション / 月 | LLM | S1 Lambda | S2 AgentCore | 合計（S1） |
|---|---:|---:|---:|---:|---:|
| S | 10 | 1.1（0.5） | 0.06 | 0.4 | **約 1.1 USD（約 170 円）** |
| M | 50 | 5.3（2.4） | 0.3 | 1.7 | **約 5.6 USD（約 840 円）** |
| L | 300 | 32（14） | 1.9 | 10.5 | **約 34 USD（約 5,000 円）** |

前の見積もり（仮定のトークンと 29 秒）は S 約 1.5 USD、M 約 7.5 USD、L 約 45 USD。差の大半は LLM（1 セッション 0.13 → 0.105 USD）と、所要の仮定（29 → 8.3 秒）による。

- S2 の見積もり: CPU は 1 vCPU を 2 秒、メモリは 1.5 GB を（29 秒 + アイドル 120 秒）とした。S2 は使わないと決めた（§6）ので、実測の所要では計算し直していない。
- 固定費は小さい。ECR（約 1 GB）で 0.1 USD、短期保持のログで 1 USD 未満。IAM ロールで Bedrock を呼ぶので、Secrets Manager も増えない。
- 足していないもの: 無料枠。AgentCore Memory（1,000 イベントあたり 0.25 USD。L では月約 19 USD になるので使わない）。常時稼働の DB。
- **費用の上限は構成で決まる。** 呼び出し元の 1 日の回数制限と、1 回の上限を掛けたものが、最悪の場合の月額になる。

### message threads の実測（2026-11-28）

`DAK_ANTHROPIC_MESSAGE_THREADS=true`（Anthropic の message threads。設計は `docs/design/anthropic-message-threads.md`）の有無で、同じ質問を比べた。ツールを使うターンの 2 回目以降の要求は、有効なら `system` と `tools` を送らず、新しいメッセージだけを送る。

- **回し方（「実用途の実測」と同じ点）**: モデルは `anthropic/claude-haiku-5-5`（単価は入力 0.10 / 出力 0.50 USD / 100 万トークン）。DAK を単独起動した（uvicorn、SQLite のセッション。Lambda ではない）。どちらの設定も同じ記録用の中継を通して Messages API を呼び、中継が 1 呼び出しごとの要求の本文の大きさ（バイト）・`thread` の種類・usage・時間・HTTP の状態を記録した。架空のイベント運営の進行表で G / E / Q を各 3 回（指示は約 3.4k トークン）。呼び出しは `dak:instruction` / `dak:output_schema` / `dak:inspection: {"json_schema": …}`、G と Q は `dak:tools: []`、E は `dak:tools: {"mcp_servers": [模擬の MCP]}`。
- **違う点**: 基準線（LiteLLM の直接呼び出し）は測らず、設定の有無だけを比べた。設定ありと設定なしの 2 つの DAK（別ポート）を同時に起動し、質問ごとに交互に呼んだ。DAK は 2026-11-28 時点の main。E の模擬 MCP は部屋の空きを 1 部屋ずつ返す。質問は「長いツールループ（L）」を足した: 模擬 MCP の `next_booth` が 1 件の記録と次のトークンを返し、前の結果が無いと次の呼び出しが作れないので、モデルは並列に呼べず 12 回を順に呼ぶ（LLM の呼び出しは 13 回）。
- **数え方**: 表は 3 回の平均。「要求の大きさ」は中継が受けた本文のバイト数で、1 ターン内の全呼び出しの合計と最大。入力・出力・キャッシュ読みは Anthropic が返した usage の値の、1 ターン内の全呼び出しの合計。「呼び出し」は 1 回の LLM 呼び出しの時間の平均（1 呼び出しあたり）、「所要」は呼び出し元から見た 1 ターンの時間。最初のトークンまでの時間は測っていない（呼び出しは非ストリーミングで、時間は応答が揃うまで）。
- 費用: 表の 18 + 6 回（約 0.056 USD）に、準備の試し・やり直し・ストリーミングを足して 147 呼び出しで約 0.078 USD（上限 0.5 USD の内）。

| 操作 | message threads | LLM 呼び出し | create / continue | 要求の大きさ 合計 / 最大（バイト） | 入力 | 出力 | キャッシュ読み | 呼び出し（秒） | 所要（秒） |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|
| G | なし | 1 | – | 8,008 / 8,008 | 3,456 | 3,366 | 0 | 15.4 | 18.0 |
| G | あり | 1 | 1 / 0 | 8,035 / 8,035 | 3,456 | 3,678 | 0 | 15.6 | 15.7 |
| E | なし | 2 | – | 24,864 / 12,831 | 10,616 | 4,661 | 0 | 9.4 | 19.0 |
| E | あり | 2.3（3 / 2 / 2） | 1 / 1.3 | 13,005 / 12,061 | 13,775 | 5,704 | 0 | 10.2 | 24.1 |
| Q | なし | 1 | – | 2,936 / 2,936 | 1,119 | 309 | 0 | 1.67 | 1.7 |
| Q | あり | 1 | 1 / 0 | 2,963 / 2,963 | 1,119 | 281 | 0 | 1.65 | 1.7 |
| L（ツール 12 回） | なし | 13 | – | 65,417 / 7,988 | 26,536 | 1,049 | 0 | 0.83 | 11.4 |
| L（ツール 12 回） | あり | 13 | 1 / 12 | 8,054 / 2,099 | 26,536 | 997 | 0 | 0.83 | 11.3 |

読み取れたこと:

- **要求の大きさは、2 回以上呼ぶターンで大きく下がる。** L は合計 65,417 → 8,054 バイト（−88%）。2 回目以降の要求は 490〜501 バイトで、ツールの結果のぶんだけ（設定なしは 2.5k → 8.0k バイトと伸びる）。E も、2 回呼んだ回で比べると 24.9k → 12.8k バイト（約 −49%。3 回呼んだ 1 回が合計と平均を押し上げている）。呼び出し 1 回で終わる G と Q は create の `thread` の欄ぶんの +27 バイトだけ増える。
- **入力トークンは下がらない。** L は 26,536 で全く同じ。continue でも usage の `input_tokens` はスレッド全体のぶんを数える（L の 2 回目以降は 1,245 → 2,990 と、設定なしの値と一致した）。キャッシュ読みはどちらも 0（キャッシュの印を付けていない）。usage から出した 1 ターンの費用（上の単価）は、G 0.00203 → 0.00218 USD（+8%）、E 0.00339 → 0.00423 USD（+25%）、Q 0.000266 → 0.000252 USD（−5%）、L 0.00318 → 0.00315 USD（−1%）。入力トークンが同じ G・Q・L の差は出力トークンの差だけ。E の差は入力（設定ありの 1 回が 3 回呼んだ）と出力（長い出力の回があった）の両方で、増えた額の約 6 割が出力。どれも 3 回では設定の影響とばらつきを分けきれず、設定で費用がはっきり下がる・上がるとは言えない。請求額そのものは確かめていない。
- **1 呼び出しの時間と 1 ターンの所要も変わらない**（最初のトークンまでの時間は測っていない）。L は 1 呼び出し 0.83 秒、所要 11.4 → 11.3 秒。要求の本文が小さくなったことによる短縮は、この回線では 0.01 秒の桁にも出なかった。G の「所要」の差（18.0 → 15.7 秒）は呼び出しの時間の差ではない（原因は確かめていない。質問ごとに設定なしを先に呼んだので、その DAK の側の 1 回目の準備が入った、と見ている）。呼び出しの時間は同じ（15.4 → 15.6 秒。「実用途の実測」の「所要時間（LLM 以外）」と同じもの）。E の差（19.0 → 24.1 秒）は、設定ありの 1 回が 3 回呼び（出力 3.5k + 3.6k トークン）、別の 1 回の出力が 6.3k トークンと長かったためで、モデルの出力量のばらつきと見ている（3 回では分けきれない）。
- **continue が 404 になった回数は 0。** 全 147 呼び出し（準備の試しとやり直しを含む）が 200 だった。continue は 55 回（表の回は E 4・L 36、ストリーミング 12、やり直しの回 3）。ただし失効の 404（スレッドが一定時間で消える）は、測った間隔が数秒なので**起きていない・起こしていない**。失効後の送り直しはテスト（`agent/tests/test_harness.py` の `test_message_thread_expired_is_sent_again_whole_as_create`）で見るだけで、実 API では未確認。
- **実 API の受理**（設計文書 8 章で未検証だったもの）: `thread` の欄と beta header の付いた create、`system` と `tools` を外し `tool_result` だけを送る continue を、実 API が受けた（55 回とも 200、`msg_…` の id で続いた）。応答に `thread` を使ったことを示す欄があるかは見ていない。

ストリーミング（`/run_sse` の `streaming: true`）: 設定ありで L を 1 回回した。13 回の呼び出しがすべてストリーム（`stream: true`）で、1 回目が create、2〜13 回目が continue（要求は 524〜535 バイト）、すべて 200 だった。ストリームの `message_start` の `id` を端から端まで拾い、次の要求の `previous_message_id` にできている（設計文書 8 章で未検証だったものの 1 つ）。入力トークンは非ストリーミングの L と同じ並び（1,089 → 2,990）。

#### 採否の案

**message threads は opt-in のまま残す（既定は off）ことを案とする。** 外す案も数値の上では成り立つので、決めるのは利用者。

- 残す理由: 1 ターンの要求の大きさが、ツールを多く呼ぶほど下がる（12 回のループで −88%）。実 API で create / continue（ストリーミングも）が動き、404 は出なかった。off のままなら何も変わらない。
- 既定にしない理由: 入力トークン・費用・1 呼び出しの時間の改善は、この測定では出なかった（1 ターンの費用の差は −5%〜+25% で、出力の長さと呼び出し回数のばらつきと見ている。3 回では分けきれない）。最初のトークンまでの時間は測っていない。下がるのは要求の本文の大きさだけで、それが効くのは送信の帯域や要求の大きさの上限が詰まる環境だけ。一方で、スレッドの中身は Anthropic 側に一定時間残り、ZDR（ゼロデータ保持）の対象外になる。beta でもある。
- 外す案の理由: 上の費用・時間の改善が無いので、保守するコード（`ThreadingLiteLLMClient` など）に見合わないと見るなら外す。
- 見直す条件: thread のトークンがキャッシュ読みの単価で数えられるなど、請求か時間で差が出るとき。測るなら、キャッシュの印を付けた設定ありと、請求額（usage でなく）で比べる。

## 5. 直す作業

| 順 | 内容 |
|---|---|
| 1 | セッションごとの有効スキル・モード・指示（混線の不具合）|
| 2 | 指示と出力スキーマを、呼び出しごとに指定する（書式は [call_config.md](call_config.md)）|
| 3 | ツールを、呼び出しごとに選ぶ（なし・一部・呼び出し元の MCP）|
| 4 | 最小の呼び出しの上乗せが 0 であることを、CI で保証する |
| 5 | 上限、検査と再試行、モデルの選択を、呼び出しごとに指定する |
| 6 | 実用途で実測し、直接呼び出しとの差を要因ごとに説明する |
| 並行 | AgentCore Runtime と Lambda の実現性を実機で確かめ、実行環境を選ぶ（DAK の改修とは独立）|
| 7 | AWS のサーバレス環境に配置する。「並行」の検証で Lambda（S1）に決めた。その検証で残ったこと: 起動を Init の上限 10 秒に収める、結果の受け取り方（決定: Event + ポーリング）、別の Lambda からの IAM 認証の呼び出し（§3 の「dev での実機の確認」で確認済み）、読み取り専用のルートファイルシステムの扱い（`agent.json` をビルド時に作る、`uv run` を使わない）を引き継ぐか決める、呼び出しごとのセッションなら `/tmp` の SQLite を外せるか決める |
| 8 | ツールと出力スキーマを一緒に使っても、スキーマと検査が効くようにする（6 の実測で見つかった差。§4 の「実用途の実測」）|

## 6. 決定事項と未決事項

| 論点 | 状態 | 内容 |
|---|---|---|
| データの所在 | **決定（2026-09-21）** | Global CRIS を許可する（モデルの経路がもともと Global のため）|
| 実行環境 | **決定（2026-10-08）** | Lambda（S1）を選んだ。比較は下の表。AgentCore Runtime のイメージの上限 2 GB（引き上げ不可）は、今のイメージ（767 MB・圧縮 253 MB）では問題にならなかった |
| 費用の上限 | 未決 | 1 日 N 回 × 1 回の上限が、最悪の場合の月額になる |
| ツールあり + 出力スキーマの検査 | 未決（§5 の 8） | ツールと出力スキーマを一緒に使うと、スキーマに合わない応答が検査されずに返る（「実用途の実測」の E で 3 回中 2 回）。直すまで、ツールを使う修正では呼び出し元が応答を検査し直す |
| Luna での実測 | 未実測 | 「実用途の実測」は Claude Haiku 5.5 で測った。Luna の生成時間（API Gateway の 30 秒）、推論トークンの量、Responses 経路のキャッシュは見積もりのまま |
| プロンプトキャッシュ | 未決 | 「実用途の実測」では基準線も DAK もキャッシュ読みが 0（どちらもキャッシュの印を付けない）。指示は毎回同じなので、効かせれば両方の入力の費用が下がる。経路ごとに有効にするかは `docs/design/prompt_cache_evaluation.md` の結果（既定では有効にしない）のまま |

### 実行環境の比較（2026-10-08）

§3 の S1 と S2 の実測、イメージの大きさによる。各数値は 1 回の測定で、詳しくは §3。

| 観点 | S1: Lambda | S2: AgentCore Runtime |
|---|---|---|
| イメージの上限 | 10 GB（767 MB は 8%） | 2 GB・引き上げ不可（767 MB は 38%、圧縮 253 MB は 13%） |
| CPU | arm64 で確かめた（x86_64 も選べるが、試していない） | ARM64 だけ |
| 入口 | AWS Lambda Web Adapter で今のサーバのまま動いた（読み取り専用のルートファイルシステムのため、`agent.json` をビルド時に作り、`uv run` を使わなかった） | `/ping` と `/invocations`（または A2A）の入口が要る |
| コールドスタート | 初回 18.7 秒（Init が上限 10 秒で打ち切られて再実行）。2 回目 0.8 秒 | 作った直後の初回 30.2 秒、別のセッションの初回 10.5 秒、同じセッション 1.5 秒 |
| 30 秒を超えるターン | 同期 `Invoke` で 379 秒まで受け取れた（上限 15 分）。非同期 Event は応答を返さず、失敗時に最大 2 回再試行する（二重実行になりうる。未実測） | 同期とストリーミングで 120 秒まで受け取れた（上限は同期 15 分、ストリーミング 60 分、非同期ジョブ 8 時間） |
| 状態 | 実行中は別のコンテナが受けるとセッションが見えない | セッション ID ごとに別のプロセス。アイドルで回収される |
| 呼び出しの認証 | IAM（`lambda:InvokeFunction`）で許可と拒否を確かめた | SigV4（`InvokeAgentRuntime`）で許可と拒否を確かめた |
| 別の Lambda から | 成功（`Event` + ポーリング） | 未実施 |
| 配置の権限 | 関数の名前で絞れる | 作成の中のエンドポイントとワークロード ID が名前の決まる前に評価され、名前だけでは絞れない。アカウントで初回にサービスにリンクされたロールが要る |
| 費用 | §4 の見積もりで月 300 セッションなら 6.7 USD | 未計測（Lambda に決めたので測らない）。§4 の見積もりで 10.5 USD |
| 呼び出し元との相性 | 呼び出し元が Lambda なら同じ仕組みで配置・運用できる | A2A の task をそのまま使える |

Lambda を選んだ理由: 呼び出し元が Lambda で、1 回の呼び出しを「上限つき・状態を持たない」ものにする方針（§3 共通）なら、S2 のセッションや非同期ジョブの利点を使わない。今の DAK の入口のまま動き、x86 も選べ、費用の見積もりも低い。2 GB の懸念は今は当たらないので、ストリーミングや 15 分を超えるジョブが要るときは S2 に移せる。
