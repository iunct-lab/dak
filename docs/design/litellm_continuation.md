# LiteLLM 依存の継続方針: 継続 + 緩和策を採る

この文書は、2026-03 の LiteLLM のサプライチェーン攻撃を踏まえて、DAK が litellm に依存し続けるかを決め、根拠と再評価の条件を残す。CHARTER の原則「Multi-LLM 中立」（モデルを 1 社に縛らない）を損なわないことが前提。

調べた版: litellm 1.105.1、google-adk 2.12.0、openai 2.44.0（2026-11 の `agent/uv.lock`）。パスは `agent/` 起点（`<adk>` = `agent/.venv/lib/python3.12/site-packages/google/adk`）。実 LLM の呼び出しは行っていない。

## 1. 背景

### 2026-03 のインシデント（GHSA-5mg7-485q-xm76）

影響版の範囲と手口は、GitHub Advisory Database の GHSA-5mg7-485q-xm76（https://github.com/advisories/GHSA-5mg7-485q-xm76、2026-12-26 確認）と、advisory が参照する公式のインシデント報告（https://docs.litellm.ai/blog/security-update-march-2026、2026-12-26 確認）の範囲で書く。advisory によると、パッケージ `litellm`、影響版 `>= 1.82.7, <= 1.82.8`、修正版の指定なし、公開 2026-03-25。公式の報告は、悪性版は PyPI から削除済みだとする。同報告は調査中の状態で書かれていて（最終更新の表示は 2026-03-27。2026-03-30 の追記がある）、手口の一部は推定として述べている。

- litellm 1.82.7 / 1.82.8 が悪性版として PyPI に公開された。公開されていたのは 2026-03-24 の 10:39 UTC から約 40 分で、その後 PyPI が隔離した。GitHub のソースから入れた場合と、公式の LiteLLM Proxy の Docker イメージは影響を受けていない
- 経路: advisory は、依存の trivy が悪用されて API トークンが漏れた後に、2 つの版が PyPI に上げられたとする。公式の報告は、CI/CD のセキュリティ走査に使っていた Trivy が発端と考えており、初期の証拠からは、攻撃者が公式の CI/CD を迂回して PyPI に直接上げたとみられる、とする
- 中身: 悪性のコードは `proxy_server.py`（両方の版）と `litellm_init.pth`（1.82.8）にあった。advisory は、自動で有効になるマルウェアが認証情報とファイルを集めて外部の API に送る、とする。公式の報告は、環境変数・SSH 鍵・クラウド（AWS / GCP / Azure）の認証情報・Kubernetes のトークン・データベースのパスワードを集め、暗号化して `models.litellm.cloud`（BerriAI / LiteLLM の公式のドメインではない）に送る credential stealer が含まれていたようだ、とする
- **影響はプロキシの利用に限らない**: 公式の報告は、pip で影響版を入れた場合や、AI エージェントのフレームワークなどが版を固定せずに推移的な依存として引き込んだ場合も、影響を受けうるとする。advisory は、入れて実行した人は、litellm の環境から使える認証情報が漏れたとみなして失効・交換すべきだとする
- 事後: 公式の報告によると、メンテナの認証情報を交換し、分離した環境と厳しいゲートを持つ新しい CI/CD から v1.83.0 を出した。GHCR の Docker イメージは v1.83.0-nightly から cosign で署名している

### 現行の確認事実

| 項目 | 事実 | 根拠 |
|---|---|---|
| ロック版 | litellm 1.105.1（悪性版 1.82.7 / 1.82.8 と一致しない。2026-10-14 に PyPI へ上がった版） | `agent/uv.lock:1395-1396`、公開日は `agent/uv.lock:1418` の `upload-time` |
| ハッシュ | sdist と wheel を sha256 付きで固定 | `agent/uv.lock:1418-1426` |
| 宣言 | 下限だけ `litellm>=1.91.0`。extras（`[proxy]` 等）なし | `agent/pyproject.toml:24`、`agent/uv.lock:547` |
| 他のロック | `tests/integration` も litellm 1.105.1（`>=1.104.0`）。bff・cli・mcp-server・maintenance に litellm は無い | `tests/integration/pyproject.toml:19`、`tests/integration/uv.lock:1303-1326` |
| インストール | compose 用は `uv sync --locked`（ロックとずれたらビルドが止まる）、Lambda 用はハッシュつきの `uv export` を `pip install` に渡す | `agent/Dockerfile:18,33`、`agent/Dockerfile.lambda:21-22` |

### litellm の使い方（4 種類。SDK のみ）

1. `LiteLlm`（ADK のラッパー）の生成: `agent/dak_agent/agent.py:72`、`agent/dak_agent/adaptive_agent.py:637`（呼び出しごとのモデル切り替え `dak:model`）。どちらも `agent/dak_agent/harness.py:1127-1134` の `lite_llm_for` で組み立てる。ほかに、手動の計測スクリプト `agent/scripts/measure_prompt_cache.py:72`（本番経路ではない。`--api-base` で送信先を指せるが、渡すのは手元で回す人。下の注記）
2. 直接の `litellm.completion`: `agent/dak_agent/meta_llm.py:46,54`（Meta-Agent の JSON 応答。呼び出し元は `agent/dak_agent/mode_manager.py:326-328`）。本番経路ではないが、統合テストの実 LLM スモーク `tests/integration/test_smoke_real_llm.py:164` の `test_minimal_overhead_matches_direct_call`（`:178`）と、ツール引数の判定 `tests/integration/tool_args.py:65` も直接呼ぶ。どちらも `api_base` は渡さない
3. 直接の `litellm.get_model_info`: `agent/dak_agent/mode_manager.py:190`（コンテキスト窓の解決。`agent/dak_agent/harness.py:708` が使う）
4. モデル名の正規化: `agent/dak_agent/config.py:155-159`（裸の `gemini-…` に `gemini/` を付け、Vertex ではなく API キーの AI Studio に向ける）

本番経路（`agent.py`・`adaptive_agent.py`・`meta_llm.py` と、`LiteLlm` を組み立てる `harness.py` の `lite_llm_for`）に、`api_base` / `base_url` を LiteLlm や litellm に渡すコードは無く、エンドポイントは運用者の環境変数（`OLLAMA_API_BASE`、`OPENAI_API_BASE`。`docker-compose.yml:22`、`docker-compose.llamacpp.yml:22`、`docker-compose.cloud-llm.yml:38`）だけで決まる。手動の計測スクリプトだけは CLI の `--api-base` を `LiteLlm` に渡して送信先を指せる（`agent/scripts/measure_prompt_cache.py:71-72,92,96`。スタンドインのサーバで動作を確かめるための引数）が、値を渡すのは手元で回す人で、API の呼び出し元ではない。範囲の確認: `grep -rn "api_base\|base_url" agent/dak_agent agent/scripts tests/integration/test_smoke_real_llm.py tests/integration/tool_args.py` で、LiteLlm・litellm に渡している当たりは計測スクリプトだけ（ほかの当たりは httpx のクライアントや URL の組み立てで、litellm には渡らない）。呼び出し元が影響できるのはモデル名（`dak:model`）だけで、運用者の許可リスト `DAK_ALLOWED_MODELS` にあるものに限られ、未設定なら誰も選べない（`agent/dak_agent/call_config.py:49-52,222-246`）。

## 2. 対象範囲: SDK とプロキシを分ける

| 面 | DAK の利用 | 結論 |
|---|---|---|
| litellm SDK（`import litellm`、`LiteLlm`） | 上の 4 種類で使う | **対象**。2026-03 の攻撃は PyPI の配布物そのものが悪性だったので、SDK だけでも影響を受ける。防ぐのは「どの版を入れるか」の側 |
| litellm プロキシ（サーバ、`litellm.proxy`、`[proxy]` extra） | 使わない。`agent/dak_agent/` に import が無く、compose・deploy にプロキシのサービスも無い。extras も選んでいない | **非該当**。プロキシ固有の脆弱性（SSTI / RCE / SQLi 等）は DAK の面に無い |

注意: `agent/tests/test_mcp_result_conversion_probe.py` は `litellm.proxy` の挙動を隔離環境で録ったフィクスチャを読むだけで、DAK のコードから `litellm.proxy` を import してはいない。

現行のロック（1.105.1）は悪性版を含まないので、**今の DAK に被害は無い**。残るリスクは、将来の bump で再び悪性版が入ること。

## 3. 選択肢の比較

ネイティブ代替の確認（google-adk 2.12.0）:

- Anthropic の API キー直: **`AnthropicLlm`**（`<adk>/models/anthropic_llm.py:979`）。`Claude`（同 `:1443`）は **Vertex AI 専用**で、裸の `claude-.*` はレジストリで `Claude` に向く（`<adk>/models/__init__.py:78`）。agent のロックに `anthropic` パッケージは無く、追加が要る
- OpenAI 互換（OpenAI・llama.cpp・理論上 Ollama）: `OpenAILlm`（`<adk>/integrations/openai/_openai_llm.py:338`）。`google.adk.labs.openai` は互換エイリアスで、新規は `integrations.openai` から import する旨が書かれている（`<adk>/labs/openai/__init__.py:15-25`）。"experimental" の明示はソース上に見つからなかった（位置づけは 6 章）。`google-adk[openai]` が要る
- Gemini: `Gemini`（`<adk>/models/google_llm.py:99`）がネイティブ
- **Bedrock: ネイティブ経路が無い**（`anthropic_llm.py` の client は Anthropic と Vertex のみ。`bedrock/` は LiteLlm のまま、`<adk>/models/__init__.py:91`）
- Ollama: ネイティブ無し（`Gemma3Ollama` も LiteLlm 派生、`<adk>/models/gemma_llm.py:374-380`）
- litellm を `BaseLlm` の外で使う `meta_llm`（種類 2）と `get_model_info`（種類 3）は、ネイティブ化しても別の置き換えが要る

| 観点 | A. 継続 + 緩和策 | B. 部分移行（Gemini は `Gemini`、Anthropic 直は `AnthropicLlm`、OpenAI 互換は `OpenAILlm`） | C. 全面置換（自前の `BaseLlm` で全経路） |
|---|---|---|---|
| モデル対応 | 今の 6 経路（Gemini / OpenAI / Anthropic / Ollama / llama.cpp / Bedrock）がそのまま動く | Bedrock は残せず litellm が残る。Ollama・llama.cpp は `OpenAILlm(base_url=…)` で届く見込みだが DAK との同等性は未確認 | 全経路を自前で持つ。各社の差（tool-calling・構造化出力・思考・キャッシュ）を自分で吸収 |
| 保守負担 | 追加なし。litellm の追従は今まで通り | litellm が残ったまま `anthropic` と `google-adk[openai]` が増え、**依存は減らず経路が 2 系統**になる。`meta_llm`・`get_model_info` の置き換えも別に要る | 最大。プロバイダの API 変更を DAK が追う |
| 供給元リスク | litellm を入れ続ける（緩和策で下げる） | 面は広がる（litellm + 公式 SDK 2 つ）。Bedrock を使う間は litellm のリスクが残る | litellm のリスクは消えるが、自前コードのバグと各 SDK の直接依存が残る |
| 緩和策の効き方 | 4 章の策がそのまま効く | 同じ策が要る（litellm が残る） | 不要（litellm が無い） |

## 4. 判断

**A（継続 + 緩和策）を採る。B は再評価の条件が揃うまで採らない。C は採らない。**

根拠:

1. Bedrock にネイティブ経路が無く、`meta_llm` と `get_model_info` は ADK の `BaseLlm` の外にある。B をやっても litellm は残り、足すのは `anthropic` と `google-adk[openai]` の 2 依存で、供給元の面は減らず増える
2. 今のロックは安全で、リスクは「将来の bump」に絞られる。今それを止めているのはロックのハッシュ固定と、ロックを変える PR をマージ判定（`security:lockfile` の項目）が人の確認に回して止めること（下の「ロックの固定」）で、移行の大きな変更を要しない。公開から一定期間経たない版を選ばない策は、各 `pyproject.toml` の `[tool.uv] exclude-newer` で入れた（下の「緩和策」）が、悪性版がその期間を超えて残る場合は防げないので、根拠の中心には数えない
3. C は、各社の差の吸収を自前で持つコストが、得る安全性に見合わない。CHARTER の Multi-LLM 中立を保つ手段としても litellm の方が小さい

### 緩和策（A）と現状

- **extras を使わない・`api_base` に呼び出し元の値を渡さない**: 現状で満たしている（1 章）。変えない
- **公開直後の版を入れない（クールオフ）**: 各 `pyproject.toml` の `[tool.uv] exclude-newer`（期間の値の正本）で、lock を作り直すときに公開から期間が経っていない版を選ばない（`docs/maintenance/README.md` の「依存の変更（ロックファイル）」）。前は仕組みが無かった。待たずに入れる版は `exclude-newer-package` でそのパッケージだけ外す。Dependabot の設定は置いていないので `cooldown` は無く、Dependabot の PR も来ない（`docs/maintenance/README.md:24`）。`maintenance/src/dak_maintenance/decide.py:40-68` のマージ判定と `risk.py` は公開からの経過日数を見ない。依存を上げる PR は人が作る（`docs/maintenance/README.md:28`）。開発者の手元でのインストール時の強制は、この設定の外で、リポジトリから確かめられないので数えない
- **ロックの固定**: `uv.lock` のハッシュ固定で、悪性版が勝手に入ることは無い。compose 用のイメージは `uv sync --locked` でロックとずれたらビルドが止まり（`agent/Dockerfile:18,33`）、Lambda 用のイメージはハッシュつきの requirements を pip が SHA-256 で照合して入れる（`agent/Dockerfile.lambda:21-22`）。ロックを変える PR を人の確認 [聞く] に回して止めるのは、マージ判定の `security:lockfile` の項目（`docs/maintenance/README.md:28`。判定の実装はこのリポジトリの外にあり、ここでは確かめていない）。`dak-maint triage` の `auto-merge` は判定の出力（標準出力の JSON と `GITHUB_OUTPUT`）にすぎず、それだけではマージしない（`maintenance/src/dak_maintenance/decide.py:56-62`、`maintenance/src/dak_maintenance/cli.py:152-171`）。`decide()` にロックを理由にした分岐は無い
- **egress 制限（agent コンテナの送信先を既知のプロバイダだけにする）**: インシデントの送出先も止められるが、コンテナ実行基盤の変更で、この設計判断の範囲外

## 5. 次の作業（候補。まだ着手していない）

- litellm を上げるときの確認手順を決める（PyPI の Trusted Publishing / 署名の確認。公開からの経過日数は `exclude-newer` が見る）。進めるなら: `docs/maintenance/README.md` と DAK スキル `agent/skills/dependency_maintenance/` に確認を 1 項目足すところまで。triage の自動マージ判定に経過日数を足すかは、その作業の設計で決める（`dak-maint` は今は手で回すだけで、定期の自動マージは無いため）
- `tests/integration` の litellm の扱い（agent と同じ版に揃える決まり）を書く。進めるなら: 依存の更新手順に 1 行足す
- egress 制限。進めるなら: 実行基盤（compose / deploy）の変更として、許可するプロバイダの一覧づくりから
- B の実験。進めるなら: 再評価の条件（下）が揃ってから、Gemini だけ `Gemini` に向ける小さな変更（`get_litellm_model_name` の同等性を確かめる）

### B の再評価の条件

次のいずれかが起きたら、この文書を見直す。

- Bedrock を使う経路をやめる、または ADK にネイティブの Bedrock クラスが入る（今は無い）
- `meta_llm` と `get_model_info` を ADK の `BaseLlm` 経由や DAK 側の窓の表に置き換えて、litellm を `LiteLlm` の生成だけに絞れる
- litellm で再び悪性版などの供給元の事故が起きる（2026-03 に続く事故）
- `OpenAILlm` の位置づけ（experimental か stable か）が公式に確認でき、Ollama・llama.cpp で tool-calling・構造化出力の同等性が確かめられる

## 6. 未検証事項

- `labs.openai` が experimental かの公式な位置づけ。ソース上は互換エイリアスの記述だけ（"experimental" の明示は無い）
- 各ネイティブ経路の DAK での挙動の同等性: Gemini の API キー経路・thinking・構造化出力・コンテキストキャッシュ、Ollama と llama.cpp の tool-calling、`AnthropicLlm` の実機動作（`anthropic` が未導入のため試していない）

## 7. コードの変更

なし。`agent/pyproject.toml` のコメントも変えない。
