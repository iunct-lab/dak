# 公開リポジトリ（Private から main のツリーだけを送る）

PBI #822（要望 #821）。開発用のリポジトリを Private にし、公開は別のリポジトリに新しい履歴で main のツリーだけを送る。

- 開発は Private の開発用リポジトリ（以下 `<private>`）。Issue・Project・PR・レビュー・リリースタグは全部ここ
- 公開は `iunct-lab/dak`（以下 `<public>`）。Private の main の**ツリー**だけを受け取り、Private のコミットは 1 つも入らない
- 送るのは `ops-kit public-sync`（共通キットの `bin/ops-kit`。公開先は `ops.config.json` の `publicSync.target`）
- 公開する前に 1 回、共通キットのスキル `public-release-gate`（2 ランナーの網羅チェック）を通す（#828）

## 仕組み

仕組みそのもの（ツリーだけを送る、初回と 2 回目、`--adopted`、ホームパスとメールアドレスの検査、`--dry-run`、公開側の 1 式）は共通キットの `ops-kit/README.md` の「公開リポジトリへの同期」（Private の名前の検査はキットの `public-sync.ts`）。ここにはこのリポジトリの値だけを置く。`<private>` の名前は追跡するファイルに書かない（公開に出すツリーに入ると同期が止まる。名前は PBI #822 の決定ログ）。

`ops.config.json` の `publicSync`:

- `exclude`: 公開側に出さないファイル。何を・なぜ外したかは、追跡する文書に書かない（公開に出すツリーに入り、出さないものの説明を公開側に載せることになる）
- `allowRefs`: 使わない（外したパスを文書が名指ししてよい、という例外を作らない）
- `rewrite`: なし。`SECURITY.md` と Issue テンプレはキットの 1 式が入る

## 回し方

1. Private の main の作業ツリーでなく、`git fetch origin && D=$(mktemp -d)/pub-src && git worktree add --detach "$D" origin/main && cd "$D"` の上で `ops-kit public-sync --dry-run` を回し、送るツリーを見る（キットは設定を今のディレクトリから上へ探し、ツリーは `origin/main` から作るので、設定も main と揃える）。終わったら `git worktree remove "$D"`
2. 改名（#829）の前は、今のリポジトリが公開先と同じ名前なので、改名後の `<private>` の owner/name と空の公開先を渡して回す（何も送らない）:
   ```bash
   B=$(mktemp -d)/pub.git; git init -q --bare "$B"
   GH_REPO=<private の owner/name> ops-kit public-sync --dry-run --target-url "$B"
   ```
   改名の後は、clone ごとに `origin` を（worktree は clone の設定を共有する） `git remote set-url origin <private の URL>` で新しい名前に直し（キットは Private の名前を `GH_REPO`、無ければ `origin` から読む。古い URL のままだと公開先と同じ名前になって止まり、公開リポジトリを作った後は古い URL が公開側を指す）、`GH_REPO` も `--target-url` も付けない
3. 初回（#830）は、空の `<public>` の main へ根のコミットを**直接 push する**（PR は出ない）。dry-run の `with tree <sha>` を確かめてから送る
4. 2 回目からは `ops-kit public-sync` が `sync/<sha>` の PR を出すので、`<public>` の CI を見る。赤なら、その同期の PR を閉じてから Private で直して同期をやり直す（開いたままだと「sync PR #n is still open」で止まる）
5. 同期の PR は `<public>` で **Rebase and merge** でマージする（次の同期が本文の `Private-Main:` で前回を見つけるため）
6. `a document names a path the sync leaves out` で止まったら: 文書から外したパスの名指しを消す。`publicSync.allowRefs` に足して通さない

## 公開側で動く workflow

Private では何も動かさない。`<public>` で動くのは:

| workflow | 役目 |
|---|---|
| `ci.yml` | 同期の PR のテスト（secrets を使わない。Private 側の PR はこのファイルを `local-ci.ts` で回す） |
| `labels.yml` | `.github/labels.yml` のラベルの同期 |
| `close-pull-requests.yml` | キットの 1 式。メンバーと `sync/*` 以外の PR を方針の返信つきで閉じる |

## 公開側で受けるもの

- 要望（不具合も要望の形）: `<public>` の Issue の Request テンプレだけ。受けたら `request-to-backlog` の「公開側の Issue から」で Private の要望 Issue にする。公開側に Private の番号・内部の情報を書かない
- 脆弱性: `SECURITY.md` の案内の Security Advisory
- 質問: Discussions
- Pull Request: 受け付けない（上の `close-pull-requests.yml`）

## 公開する日

改名と Private 化（#829）のあとに、公開（#830）をした。手順は各 Task の本文。経緯は PBI #822 の決定ログ（Private）。
