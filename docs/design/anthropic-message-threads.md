# Anthropic の message threads を LiteLLM / ADK の経路で送れるかの確認

Anthropic の message threads を DAK の opt-in の設定で使えるようにする前に、LiteLLM / ADK の経路で要求を作れるかを確かめた結果と、採る経路を残す。message threads は beta（beta header `message-threads-2026-08-12`）で、最初の要求に `"thread": {"type": "create"}` と全文を送り、後の要求は `"thread": {"type": "continue", "previous_message_id": "<前の応答の id>"}` と新しいメッセージだけを送り、`system` と `tools` は省く（仕様: https://platform.claude.com/docs/en/build-with-claude/message-threads ）。

調べた版: litellm 1.105.1、google-adk 2.12.0（2026-11 の `agent/uv.lock`）。パスは `agent/` 起点（`<adk>` = `agent/.venv/lib/python3.12/site-packages/google/adk`、`<litellm>` = `agent/.venv/lib/python3.12/site-packages/litellm`）。**実の Anthropic API は呼んでいない**。要求の本文と header は、偽 LLM（`tests/integration/fake_llm/app.py`）を単独で起動し、その手前に置いた中継（本文と header を記録するだけのもの。リポジトリには入れていない）の記録で確かめた。統合スタックは使っていない（確かめたいのは LiteLLM が作る本文で、エージェントのコンテナは要らないため）。ADK の `LiteLlm.generate_content_async` を `LlmRequest` で直接呼び、DAK の `before_model_callback` が `llm_request` を書き換えた後と同じ入力にした。

## 1. 結論

LiteLLM / ADK の経路で**渡せる**。ただし素直な経路（`extra_body`）では `thread` が載らず、応答の `id` も ADK で捨てられるので、DAK 側に小さな部品が要る（「採る経路」の節）。

| 確認項目 | 結果 | 根拠 |
|---|---|---|
| beta header | 渡せる | 下の表の B・C・D・E |
| `thread` を本文の最上位に載せる | `extra_body` では**載らない**。completion の追加引数 `thread=` では**載る** | 表の B・C（`extra_body` というキーのまま入る）と D |
| continue で `system`・`tools` を外し、差分だけ送る | 渡せる（空の `system` / `tools` も送らず、キーごと無い） | 表の E・F |
| 応答の `id`（`msg_…`）を ADK の `LlmResponse` から取る | **取れない**（LiteLLM が捨て、ADK も使わない）。HTTP の応答から横取りすれば取れる | 5 章 |

## 2. 試した組み合わせと結果

`anthropic/fake-claude` を `dak:model` にした呼び出し。送った本文は偽 LLM の手前の記録（抜粋）。

| # | 組み合わせ | beta header | 本文の `thread` | `system` / `tools` | 結果 |
|---|---|---|---|---|---|
| A | 今の経路（追加引数なし） | 無し | 無し | あり / あり | 基準。キーは `max_tokens, messages, model, system, tools` |
| B | `LiteLlm(..., extra_headers={"anthropic-beta": "message-threads-2026-08-12"}, extra_body={"thread": {"type": "create"}})` | 届く | **最上位には無い**（キー `extra_body` の中に入る） | あり / あり | `thread` が効かない |
| C | ADK の要求ごとの `llm_request.config.http_options`（`headers` と `extra_body`） | 届く | B と同じ（`extra_body` の中） | あり / あり | 要求ごとに header は渡せるが `thread` は効かない |
| D | `LiteLlm(..., extra_headers=…, thread={"type": "create"})`（completion の追加引数） | 届く | `{"type": "create"}` が最上位に載る | あり / あり | `thread` が届く。キーは `max_tokens, messages, model, system, thread, tools` |
| E | continue: `system_instruction` なし・`tools` なし・`contents` は tool_result だけ。`thread` は `extra_body` 経由 | 届く | B と同じ理由で最上位に無い | **キーごと無い** | 変換は通る（`UnsupportedParamsError` などは出ない）。本文は `{"model", "max_tokens", "messages": [tool_result だけ], "extra_body": …}` |
| F | continue: 同上で `contents` が user のテキスト 1 件 | 届く | 同上 | キーごと無い | 同じく通る |
| G | 採る経路（4 章）: create → continue → continue（ツール 2 回 + 終了の台本） | 3 回とも届く | create: `{"type": "create"}`。continue: `{"type": "continue", "previous_message_id": "msg_…"}` | create のみあり。continue はキーごと無い | 2・3 回目の本文は `model, max_tokens, messages(1 件), thread` だけ |

G の送った本文（抜粋。id は偽 LLM が返した値）:

```json
{"model": "fake-claude", "max_tokens": 4096, "system": [{"type": "text", "text": "You are DAK."}], "tools": [{"name": "get_time", "…": "…"}], "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}], "thread": {"type": "create"}}
{"model": "fake-claude", "max_tokens": 4096, "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_x", "content": "{\"t\": \"1\"}"}]}], "thread": {"type": "continue", "previous_message_id": "msg_297961d3075d"}}
```

`previous_message_id` には、前の応答の `id`（`msg_…`）がそのまま入った。LiteLLM が付ける `chatcmpl-…`（5 章）を入れると、実の API では前の応答と対応しない値になる。

## 3. なぜ `extra_body` では載らないか

- ADK は `http_options.extra_body` と `LiteLlm(**kwargs)` の `extra_body` を completion の `extra_body` に渡すだけ（`<adk>/models/lite_llm.py:4190`、追加引数は `:4123`）。
- LiteLLM の Anthropic の経路は、`extra_body` を本文の最上位に展開しない。OpenAI の SDK は `extra_body` を最上位に展開するが、Anthropic の変換にはその処理が無く、本文にキー `extra_body` がそのまま入る（B・C の記録。`<litellm>/main.py` の `extra_body` の扱いは OpenRouter・Vercel・Azure などのプロバイダごとで、Anthropic の分岐は無い）。
- 一方、completion の追加の引数（`thread=`）は、Anthropic の変換が未知の引数として本文の最上位に載せる（D）。ADK の `LiteLlm(**kwargs)` は `_additional_args` に入れて completion に渡す（`lite_llm.py:3957`、`:4123`）。
- 実の API が本文のキー `extra_body` をどう扱うか（無視か 400 か）は**未検証**（実 API は呼んでいない）。どちらにしても `thread` は載らない。

## 4. 採る経路

LiteLLM と ADK の公開の拡張点だけで足りる。SDK の直接呼び出しは使わない。

1. **引数の名前**: `thread`（completion の最上位の追加引数。値は `{"type": "create"}` か `{"type": "continue", "previous_message_id": "msg_…"}`）。beta header は `extra_headers={"anthropic-beta": "message-threads-2026-08-12"}`。
2. **要求ごとの渡し方**: スレッドの種類は要求ごとに変わる（圧縮・モード切替で create に戻す）が、ADK は要求ごとに `thread=` を渡す口を持たない（`extra_body` しか無い）。そこで `before_model_callback` が `llm_request.config.http_options` に `extra_body={"thread": {…}}` を置き（beta header は要求ごとではなく、このクライアントで作る `LiteLlm` の `extra_headers` で付ける。同じモデルの thread の無い要求（圧縮の要約・検査の作り直し）にも付く）、`LiteLLMClient` を継ぐ小さなクライアント（`LiteLlm(model=…, llm_client=…)` で渡す。ADK の `llm_client` の欄は `lite_llm.py:3938`、呼び出しは `:4631`）の `acompletion` が、受け取った `extra_body` から `thread` を取り出して最上位の引数 `thread=` に付け替えて LiteLLM を呼ぶ。`extra_body` に他の欄が残らなければ `extra_body` は外す。付け替えるのはこのクライアントだけなので、Anthropic 以外のモデルと設定が無いときは今の経路のまま（`thread` も header も付かない）。
3. **continue で外すもの**: `before_model_callback` で `llm_request.config.system_instruction = None`、`llm_request.config.tools = None`にし、`llm_request.contents` を前の応答より後の部分（tool_result など新しいメッセージ）だけにする。LiteLLM の変換は、`system` と `tools` のキーごと本文から落とす（E・F・G）。空の配列や空文字は送らない。tool_result だけの `messages` でも変換は通る。
4. **`id` の取り方**: 応答の `msg_…` は、LiteLLM の `ModelResponse.id`（`chatcmpl-…`）にも ADK の `LlmResponse`（`custom_metadata`・`model_version` など）にも入らない（5 章）。次のどちらかで HTTP の応答から取る。
   - **採る**: 上の `LiteLLMClient` の継ぎに、httpx の応答フック（`event_hooks={"response": [...]}`）を持つ `AsyncHTTPHandler` を `client=` で渡し、フックで `await resp.aread()` してから `resp.json()["id"]` を読む。応答が返る前に値が入る（5 章の表）。
   - **置き場所は呼び出しごと**: `LiteLlm` はモデルごとに 1 つをキャッシュし、全セッションで共有する（`agent/dak_agent/adaptive_agent.py` の `_model_for` と `_llm_model_cache`）。クライアントやフックのインスタンスの属性に置くと、同じモデルで同時に動く別のセッションの `id` で上書きされうるので置かない。`before_model_callback` が呼び出しごとに新しい入れ物（`dict` など）を `ContextVar` に入れ、フックはその入れ物に `id` を書き、`after_model_callback` が同じ入れ物から読んでセッションの state に移す。`ContextVar` に値を set し直すのではなく入れ物の中身を書き換えるので、LiteLLM や httpx がコンテキストを複製して（`create_task` など）フックを走らせても読み手に届く。この受け渡しは実装の Task の単体テストで確かめる（この Spike では、継ぎのインスタンスに置いた値を戻った直後に読んだだけ）。
   - 採らない: `litellm.callbacks` の `CustomLogger.async_log_success_event`（`kwargs["original_response"]` に生の本文が入る）。応答が返った**後**に非同期で呼ばれ、次の要求の前に間に合う保証が無い。
5. **create に戻す条件**（実装 Task の設計）: 前の部分が変わったとき（`harness.py` の `prefix_changed` が真）、その要求で予算の省略が起きたとき（直前の応答のターンが書き換わりうる。窓に近い長いツールループでは毎回 create になる）、LiteLLM が Anthropic 向けに書き換える名前（`.` を含むなど）のツールがあるとき（LiteLLM は応答のツール名を同じ要求の tools から作る対応表で元に戻すが、continue は tools を送らない）、`id` が無いとき、continue が 404（失効）を返したとき。`prefix_changed` は `before_model_callback` の最後（`_drop_signed_thoughts_after_change`）で state に保存した前の要求の形（`request_shape`）と比べるので、保存するのは continue のために `system`・`tools`・前の `contents` を外す**前**の全文の形にする（外した後の形を保存すると、次の要求が毎回「前の部分が変わった」と判定されて create に戻る）。404 は LiteLLM の例外の対応で `litellm.NotFoundError`（status 404）になる。404 の後に全文の create で送り直すことは `agent/tests/test_harness.py` の `test_message_thread_expired_is_sent_again_whole_as_create` が見る。

## 5. 応答の `id` が取れない根拠

| 段 | 事実 | 根拠 |
|---|---|---|
| Anthropic → LiteLLM | `transform_response` は生の本文を `completion_response` に読むが、`ModelResponse.id` には使わない。`provider_specific_fields` にも `id` は入らない（`container` の `id` だけ） | `<litellm>/llms/anthropic/chat/transformation.py:2709`、`:2538`〜`:2582` |
| LiteLLM の `ModelResponse.id` | 偽 LLM が返した `msg_2b983992f3bc` ではなく、LiteLLM が作る `chatcmpl-<uuid>` | G と同じ環境の記録 |
| LiteLLM → ADK | `_model_response_to_generate_content_response` は `response.model` を `model_version` に、`usage` を `usage_metadata` に写すだけで、`response.id` は読まない。`custom_metadata` は付けない。ストリームの `chunk.id` は tool call の id にしか使わない | `<adk>/models/lite_llm.py:2956`、`:2963`、`:4448` |
| `after_model_callback` の `LlmResponse` | `custom_metadata: None`、`model_version: fake-claude` | E の実行 |
| 横取り（フック） | 応答フックで読んだ `id` は `msg_…` で、`await` から戻る前（`ModelResponse` が返った直後）にある | G と同じ環境の実行: 戻った直後に `msg_2b983992f3bc`（継ぎのインスタンスに置いた値を読んだ） |
| 横取り（`CustomLogger`） | 戻った直後は空で、0.5 秒後に `original_response` の JSON から `msg_…` が取れた | G と同じ環境の実行 |

ストリーミング（`stream=True`。Lambda の配信は SSE で呼ぶ）でも LiteLLM と ADK は `id` を捨てる（LiteLLM の Anthropic のストリームは `message_start` の `id` を読まない）。実装では、同じ応答フックがストリームを溜めずに包み、流れていく最初のイベント（`message_start`）の `message.id` を拾う（gzip は探すためだけに伸長する。ほかの符号化では `id` が取れず、次の要求は create）。確かめ方: `agent/tests/test_harness.py` の `test_message_thread_stream_id_is_read_as_it_passes`（httpx の模擬の転送）。ADK と LiteLLM のストリームを通した端から端までは、実 API の実測（`docs/architecture/serverless.md` の「message threads の実測」）で、ストリームの呼び出しが continue で続くことを確かめた。

## 6. 偽 LLM の応答の `id`

- `POST /v1/messages` の応答の `id` は呼び出しごとに**ランダム**: `msg_` + `uuid4().hex[:12]`（`tests/integration/fake_llm/app.py` の `anthropic_messages`）。固定値ではない。例: `msg_297961d3075d`。
- この確認の時点では、要求の記録（`GET /requests/{model}`）に `thread` の欄も header も無く、偽 LLM は `thread` の欄を見なかった。その後、偽 LLM に message threads を足した（create で会話を覚え、continue で組み立て直し、知らない `previous_message_id` には 404、`POST /threads/expire` で失効。記録に `thread` と `beta`）。

## 7. LiteLLM の対応状況

- 完了形（`litellm.completion` / `acompletion`）の message threads 対応の Issue・PR は見つからなかった（2026-11-18、`gh search issues|prs --repo BerriAI/litellm "message threads"`、`"message-threads-2026-08-12"`、`"previous_message_id"`）。インストールした 1.105.1 にも記述は無い（`<litellm>` で `message-threads` を grep して 0 件）。
- BerriAI/litellm#50976（2026-11-11 マージ）は、**プロキシのネイティブ `/v1/messages`** が `thread` と beta header を転送する対応で、`completion` の経路（DAK が使う）の話ではない。DAK の経路には効かない。

## 8. 未検証・この文書の外

- 実の API での失効の 404（スレッドが一定時間で消えた後の continue）。`thread` の欄・header 付きの create、`system` と `tools` なしで `tool_result` だけを送る continue、ストリームでの `id` の受け渡しは、実 API の実測（`docs/architecture/serverless.md` の「message threads の実測」）で確かめた。
