# モード切替の価値の判断（維持 / 簡素化 / 廃止）

モード切替（`switch_mode`。Meta-Agent が system 指示とツール集合を作り直す仕組み。[`docs/dynamic_mode_switching.md`](../dynamic_mode_switching.md)）を、切替あり / なしの実測で比べ、維持・簡素化・廃止のどれにするかを決める。
関連: プレフィックスキャッシュとの関係は [`prompt_cache_evaluation.md`](prompt_cache_evaluation.md) と [`../architecture/harness_engineering.md`](../architecture/harness_engineering.md)、他のハーネスの調査は [`../comparison/harness-survey-2026-09/claude-code-and-others.md`](../comparison/harness-survey-2026-09/claude-code-and-others.md)。
測ったのは各側 1 回だけで、数値は強い根拠にならない。この文書は、1 回の測定から言えることと言えないことを分け、残りを根拠の層（コードを読んだ事実 / 動いた事実 / 未検証）に分けて書く。推測には「仮説」と印を付ける。

## 1. 測定結果

測定環境: GPU の無い arm64 の Linux。Ollama を CPU だけで動かし、`llama3.2:3b`（`ollama_chat/llama3.2:3b`）を使った。測る前にモデルを 1 回呼んで温めた。1 ターンの上限は 900 秒、各側 **1 回**。

同じ `agent` サービスを `DISABLE_MODE_SWITCHING` だけ変えて 2 回起動し、同じ 4 ターンの台本を送った（設定ファイルの mount もテスト用の env も両側で同じ）。台本と期待ツールは `tests/integration/test_mode_switch_eval.py` の `SCRIPT`（35 行目から）、計測と表の出力は同じファイルのテスト `test_mode_switch_tool_accuracy_tokens_and_time`。

回し方（リポジトリの root で。`.env` に `POSTGRES_PASSWORD` が要る。無ければ `echo "POSTGRES_PASSWORD=$(openssl rand -hex 32)" >> .env`。Ollama がホストで動いていて `ollama pull llama3.2:3b` 済みであること）。`DISABLE_MODE_SWITCHING` は compose と pytest に同じ値を渡す（`docker-compose.local-llm.yml` の冒頭のコメント）。`false` と `true` で 2 回回す:

```bash
export LOCAL_MODEL_NAME=ollama_chat/llama3.2:3b
ollama run llama3.2:3b "hello" > /dev/null   # 測る前に 1 回呼んでモデルを温める
for side in false true; do
  DISABLE_MODE_SWITCHING=$side \
  COMPOSE_FILE=$(./scripts/compose_files.sh test):docker-compose.local-llm.yml \
    docker compose up -d --build --wait
  (cd tests/integration && uv sync && \
    DISABLE_MODE_SWITCHING=$side DAK_SMOKE_REAL_LLM=1 DAK_AGENT_RUN_TIMEOUT=900 \
    uv run pytest test_mode_switch_eval.py -s -q)
  COMPOSE_FILE=$(./scripts/compose_files.sh test):docker-compose.local-llm.yml \
    docker compose down -v
done
```

1 回の実行は 1 行の表を出す。次はその 2 行を並べたもの（実測の出力そのまま）。

```
model: ollama_chat/llama3.2:3b; turns: 4
side           correct  tokens  total_s  per-turn seconds        tools called per turn
switching-on   4/4      36354    552.9   136.8  102.5  146.6  167.0  list_skills | enable_skill,read_file | switch_mode,search_files,adk_request_confirmation | search_files
switching-off  4/4      34810    228.1    85.1   67.7   11.1   64.1  list_skills | enable_skill,read_file | switch_mode,search_files,adk_request_confirmation | search_files
```

| 指標 | 切替あり | 切替なし |
|---|---:|---:|
| 正答（期待ツールを全部呼んだターン） | 4/4 | 4/4 |
| 累計トークン（`usageMetadata.totalTokenCount`） | 36,354 | 34,810 |
| 合計の時間（秒） | 552.9 | 228.1 |
| ターンごとの時間（秒） | 136.8 / 102.5 / 146.6 / 167.0 | 85.1 / 67.7 / 11.1 / 64.1 |

数値から言えること（各側 1 回の測定の範囲で）:

- トークンの差は 1,544（切替なしの約 4%）で小さい。ただしこれは agent 自身のモデル呼び出しだけで、Meta-Agent の分を含まない（下の注意）。
- 時間の差は 324.8 秒（切替ありが約 2.4 倍）。その大半は切替を呼ぶターン 3（146.6 対 11.1 秒、差 135.5 秒）と、その次のターン 4（167.0 対 64.1 秒、差 102.9 秒）にあり、2 ターンで差の約 73% を占める。残りはターン 1・2（差 51.7 秒と 34.8 秒）。
- 両側で呼んだツールは同じ（ターンごとの列が一致）。

読むときの注意:

- **Meta-Agent のトークンは入っていない**。切替ありの 36,354 は agent 自身のモデル呼び出しだけ。Meta-Agent の呼び出しは `litellm.completion` を直接呼び（`agent/dak_agent/meta_llm.py` の `complete_json`）、usage をどのイベントにも載せないので、実際の合計はこれより大きい。
- ターン 3 には両側とも `adk_request_confirmation` の呼び出しが出ている。確認待ちの関数呼び出しがモデルの呼び出しとして現れたもので、原因は調べていない。両側に出ているので、この測定の差の原因ではない。
- 切替が起きるのは台本のターン 3 だけ（`switch_mode` を呼ばせるターン）。ターン 1・2 は切替の前なので、そこでの両側の時間の差（136.8 対 85.1 秒、102.5 対 67.7 秒）は切替の費用では説明できない。仮説: 1 回の測定のモデルや CPU のぶれ（実行ごとの生成の長さの違いなど）。確かめていない。
- ターン 3・4 で切替ありが遅い理由は仮説: ターン 3 は Meta-Agent の呼び出し（もう 1 回のモデル呼び出し）を含み、ターン 4 は切替で system 指示とツール定義が変わったため、Ollama が先頭から入力を処理し直した。どちらも、Meta-Agent の呼び出し時間やキャッシュの効きを測っていないので、確かめていない。

## 2. 測定の条件

比較の数値は次の条件の上のものである。

- 台本の各ターンが使うツールを名指しする（「`list_skills` を使って」「`switch_mode` を呼んで」など）ので、正答の列はツールを正しく選べるかではなく、指示に従うかを測っている。両側 4/4 になるのは台本の作りによる。
- 切替なしの側でも `switch_mode` のツールはモデルに見える。呼ぶと「Mode switch requested」を返すが、切替だけが止まる（`agent/dak_agent/builtin_tools.py` の `switch_mode` は `apply_switch_request` を呼び、`agent/dak_agent/adaptive_agent.py` の `_disable_mode_switching` が切替を飛ばす）。つまり「ツールが無い」側との比較ではなく、**「ツールの定義はあるが、呼んでも何も作り直されない」側との比較**。ツール定義のぶんのトークンは両側に同じように載る。
- 切替ありのトークンに Meta-Agent の呼び出しは含まれない（1 章）。
- 各側 1 回だけの測定。分散は分からない。小型の 3B モデルで、台本は 4 ターン。
- 切替の中身（`agent/dak_agent/adaptive_agent.py` の `_perform_mode_switch`）: MCP のツールを全部取り直し、Meta-Agent に会話の要約・全ツール・スキル一覧を渡して新しい指示とツール名・スキルの選択を得る（`agent/dak_agent/mode_manager.py` の `generate_mode_config`）。結果は `_apply_session_config` で、生きているエージェントの `instruction` と `tools` に反映される。

## 3. ツールを絞る別の方式（マスク・遅延ロード）との関係

他のハーネスには、ツールを消さず全部を同じ順序で並べたまま request 時に見せる集合を絞る方式（マスク）や、ツール定義を使うときまで読み込まない方式（遅延ロード）がある（`docs/comparison/harness-survey-2026-09/claude-code-and-others.md` の原則 5 と候補 6）。ユーザーの入力に対してベクトル類似度などで関連の高い上位 N 個だけを見せる案も同じ系統で、ツール数を減らして小型モデルの呼び出し精度を上げるのが狙い。以下ではこれらを「絞る方式」と呼ぶ。

| | モード切替 | 絞る方式 |
|---|---|---|
| 見せるツール数を減らす | する（Meta-Agent の選択） | する（マスクや類似度などの選択） |
| 追加のモデル呼び出し | 切替のたびに Meta-Agent を 1 回 | 類似度やマスクなら不要（埋め込みの計算は要る場合がある） |
| system 指示を変える | 変える（Meta-Agent が書く） | 変えない |
| スキルの選択 | 兼ねる（`selected_skills`） | 兼ねない（スキルは別の仕組み） |
| 決定論 | 低い（指示は毎回モデルが生成する） | 高い（同じ入力なら同じ選択にできる） |

切り分け:

- **絞る方式で代替できそうな部分**は、ツール数の削減だけ。モード切替に固有の価値は、(a) 焦点を絞った指示を書き直すこと、(b) スキルの選択を兼ねること、の 2 つ。
- (a) と (b) に実際に価値があるかは、今回の測定では分からない（正答率に差が出ていない。5 章）。
- OSS ハーネスの調査では、遅延ロードや request 時のマスクで足りるとする実装が複数ある（上の調査の原則 5）。調査の記述であって、DAK では動かしていない。

## 4. 安定プレフィックスとの関係

プレフィックスキャッシュは先頭から一致する所までしか効かない（`docs/design/prompt_cache_evaluation.md` の 3 章）。モード切替は先頭の領域（system 指示とツール定義）を作り直す。

- 事実（コードを読んだ）: `_perform_mode_switch` は新しい指示とツール集合を作り、`_apply_session_config` が `instruction` と `tools` を置き換える（2 章）。Meta-Agent は指示を毎回生成するので、前と同じ指示になる保証はない。
- 事実（動いた）: `tests/integration/test_mode_cache_prefix.py::test_mode_switch_changes_system_instruction_and_tool_set` の台本（ファイルを読むモードへの切替）では、切替の前後で system 指示の共通の先頭は 0 文字、ツールは `read_file` が加わって集合が変わった。テストは「ツール集合が変わる」ことを固定している（`docs/architecture/harness_engineering.md` の「モード切替の前後で…」の項）。
- 方針の衝突: 先頭を安定させる方針は「ツールは削除せず、全部を同じ順序で列挙して request 時にマスクする」。切替は集合そのものを入れ替えるので、これとは両立しない。調査は、先頭を安定させるなら `switch_mode` を「フィルタ集合の切替」に縮退させるとし、モード切替の評価と合わせて決めるとしている（調査の候補 6）。
- 今回の測定はキャッシュのヒット率を測っていない（ローカルの Ollama の経路ではキャッシュの量が返らない。`docs/architecture/harness_engineering.md` の「nightly ではキャッシュのヒット率を記録しない」の項）。先頭が変わることは確かめたが、それが実際にどれだけの費用になるかは未検証。1 章のターン 4 の遅さがキャッシュ由来かも仮説のまま。

## 5. 判断

**簡素化する。** 廃止はしない。具体的には、モード切替の「Meta-Agent が system 指示を書き直し、ツール集合を入れ替える」部分を、絞る方式と安定プレフィックスの方針（ツールは全部を同じ順序で並べ、request 時のフィルタで見せる集合を切り替える。system 指示は固定）に寄せる方向を採る。

根拠:

1. 測定の範囲では、切替に正答率の利得が見えない（4/4 対 4/4）。台本が各ターンのツールを名指しするので差が出る余地が小さく、「利得が無い」とは言えず、「この台本では利得を示せなかった」までしか言えない。
2. 費用の向きは切替ありのほうが重いが、大きさは分からない。トークンは約 4%（36,354 対 34,810。Meta-Agent の分は入っていない）。時間は 552.9 対 228.1 秒で、差の約 73% が切替のターンとその次のターンにある。この集中は構造上の費用（追加のモデル呼び出し、先頭の変化）と矛盾しないが、各側 1 回で、ターン 1・2 にもぶれがあり、原因は仮説の段階。
3. 構造上の費用は、数値と別にコードで確かめた事実として残る: 切替のたびにモデル呼び出しが 1 回増え（`docs/test_matrix.md` の「Mode switching off」節: ターンの呼び出しが 3 回対 2 回）、先頭の領域が必ず変わる（4 章）。
4. 廃止にしない理由: 価値が無いことは示せていない。測っていない条件（長い会話、他のモデル、ツール数が多い構成）が、モード切替に最も効きそうな条件である。スキルの選択を兼ねる点も、絞る方式には無い。

言えること:

- この台本・この小型モデル・各側 1 回の測定では、切替の正答率の利得は見えなかった。
- 切替は構造上、追加のモデル呼び出しを 1 回足し、先頭のキャッシュ領域を壊す。
- 1 回の測定では、時間の差の大半が切替のターンと次のターンにあり、トークンの差は小さい。
- 絞る方式と安定プレフィックスで、「見せるツールを減らす」効果は切替なしに狙える見込みがある（調査の記述。DAK では未実装）。

言えないこと:

- 切替が精度を下げる・上げるという結論。分散が分からず、台本に差が出る余地が小さい。
- 切替の時間や費用の大きさ。Meta-Agent のトークンは測れておらず、時間は各側 1 回でぶれが分からない。
- 時間の差の原因（Meta-Agent の呼び出し時間か、先頭が変わったことによる再処理か）。
- 長い会話や他のモデルで同じになること。
- キャッシュを壊すことの実費。

## 6. 未検証事項

- 複数回の分散（同じ台本を何回か回し、正答率・トークン・時間の幅を見る。1 章の手順を繰り返す）。
- 長い会話での効果（切替が効きそうな、ツール数・履歴が多い場面）。
- 他のモデル（`llama3.1:8b` は CPU だけの Ollama では 1 ターンが 120 秒を超える。クラウドのモデルでは費用が出る）。
- Meta-Agent のトークンと呼び出し時間。測るには、`meta_llm.complete_json` から usage と時間を取り出す変更が要る（測定のテストの外）。
- キャッシュのヒット率。キャッシュの量を返す経路（クラウドのプロバイダの usage など）が要る。
- ターン 3 の `adk_request_confirmation` の原因。
- 台本の難しさ。ツールを名指ししない指示や、ツールが多く紛らわしい構成で、切替が選択を助けるか。

## 7. 次の一歩

この文書は判断だけで、コードは変えない。判断が求めるコードの変更は次のとおり。

1. 簡素化の方向を試す: `switch_mode` を「フィルタ集合の切替」に縮退させる案（調査の候補 6）を設計として切り出す。
2. その前に、Meta-Agent の usage と呼び出し時間を取り出す変更と、複数回の測定（6 章の最初の項目）をして、数値の根拠を強める。
3. 既定値（`DISABLE_MODE_SWITCHING` の既定は `false`。`agent/dak_agent/agent.py` の `disable_mode_switching`）を変えるかは、2 の結果を見て決める。この文書は既定値の変更を求めない。
