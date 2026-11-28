# Herdr Local Agent Router

タスク種別に応じて Cursor CLI / Codex CLI を選び、Herdr の通常ペインに対話モードで起動する独立プラグインです。実行と承認、追加入力、セッション管理は Herdr と各 CLI に任せます。

外部の分類 API、worktree 作成、自動引き継ぎは使用しません。Phase 2 として、任意導入の利用枠（quota）連携で枯渇エージェントの自動除外に対応しています。既定は無効で、未導入なら従来どおりタスク種別の優先順位だけで選びます。

## 必要環境

- macOS / Linux、Herdr 0.7.5 以降
- Python 3.9 以降（標準ライブラリのみ）
- 認証済みの Cursor CLI または Codex CLI。Herdr 0.7.5 の起動名である `cursor-agent` / `codex` が必要です（Cursor の `agent` 別名だけでは不足）。
- CLI がプラグインと Herdr サーバー双方の PATH から見えること
- （任意）利用枠連携を使う場合は quota-cli。導入方法は「利用枠（quota）連携」を参照

## Herdr から使う

リポジトリを取得したディレクトリで登録します。

```sh
herdr plugin link .
herdr plugin action invoke local.agent-router.run
```

Herdr 内の入力用 overlay はホームメニューとして動作し、次を選択できます。

| キー | 機能 |
| --- | --- |
| `t` | タスク開始。種別、エージェント（auto / cursor / codex）、本文を入力して起動 |
| `w` | 承認待ちモニターを右分割で開き、ホームを閉じる（後述） |
| `q` | 利用枠の状態と選択候補の表示。`r` で手動再取得 |
| `s` | 設定の編集・保存（後述） |
| `k` | キーバインドの導入（後述） |
| `x` / Enter | 終了 |

本文は一行入力です。Herdr 0.7.5 は `agent start` の引数に改行・タブ等の制御文字を含められないため、制御文字を含む本文はペイン作成前にエラーで終了します。本文を各 CLI の初期プロンプト引数として渡し、右側の通常ペインに起動します。入力用 overlay は終了し、以降は CLI と直接対話できます。Ctrl+C で入力を取り消せます。

初期プロンプトを `agent prompt` で後から入力する設計案は変更しています。Herdr 0.7.5 は Cursor の Workspace Trust 画面も入力可能と判定したためです。起動引数なら、CLI 自身が信頼確認・認証を処理してから本文を扱えます。ルーターは承認キーを送信しません。

キーバインドはメニューの `k`（または CLI の `python3 scripts/router.py setup-keys`）で導入できます。既存の `config.toml` に次のブロックを追加し、元ファイルを直接書き換えず候補ファイルへ `HERDR_CONFIG_PATH` を指定した `herdr config check` で検証します。TOML 不正・キー重複なら保存せず、成功時だけバックアップを取って原子的に置き換え、`herdr server reload-config` で有効化します（有効化だけ失敗した場合は保存済みの旨を表示します）。コメント行の文字列は既存バインドとして誤判定しません。導入中に元ファイルが変化した場合も競合として中断します。

```toml
[[keys.command]]
key = "prefix+alt+a"
type = "plugin_action"
command = "local.agent-router.run"
description = "Route a task"
```

手動で追加する場合は同じブロックを `config.toml` に書き、`herdr server reload-config` を実行してください。

プラグインアクションは登録時のディレクトリで実行されます。ルーターは呼び出し元ペインの ID と foreground CWD（なければ pane CWD）を取得して保持し、新規ペインへ明示的に渡します。フォーカスの変化や `terminal.new_cwd` 設定に依存しません。

## 承認待ちモニター（任意）

エージェントの起動先選択とは独立した、任意の監視画面です。ホームの `w`、またはプラグインアクション `local.agent-router.watch`（`herdr plugin action invoke local.agent-router.watch`）で、呼び出し元ペインの右に分割ペインとして開きます。監視対象は開いた時点の呼び出し元ペインが属する workspace に固定されます。監視は 2 秒ごとのポーリングで、ペインを閉じるか `x` で終了すると止まります（常駐プロセスはありません）。

| 区分 | 意味 |
| --- | --- |
| 入力待ち(Herdr) | Herdr の構造化状態 `agent_status` が `blocked`。Herdr の入力待ち判定であり、承認待ちそのものとは断定しません |
| 承認候補(非断定) | Devin のみの補助判定。Herdr が idle/unknown と報告していても、検知用の画面下部に Devin の許可選択 UI（Allow 行・Deny 行・最下部の「↑↓ select … confirm … esc cancel」）がそろっている場合 |
| 不明 | 一覧や画面の取得に失敗した、または状態変化・期限切れ後に読み直せていない。直前の待ちは解除扱いにしません |
| 検知不能 | Herdr が `unknown` を返し、補助判定もない |

- 一覧は 20 件ずつのページで表示し、総件数・表示範囲・ページ番号を示します。`>` / `next` と `<` / `prev` でページを移動でき、番号は表示中ページ内の行に対応します。対象が減ってページが無効になった場合は有効なページへ補正します。`--once` の JSON はページ分割せず全件を返します。
- 一覧の番号を入力すると、そのペインへフォーカスを移します（`agent focus`）。それ以外にキーの送信・プロンプト投入・承認・Bypass は一切行いません。承認は各 CLI の画面で行ってください。
- `n` で通知を切り替えます（既定 OFF。CLI は `--notify`）。新しい待ちの開始時に 1 回だけ、区分・ペイン ID・エージェント名だけのタイトルで `herdr notification show` を出します。本文や画面の文字列は含めません。同じ待ちの間は seq が変わっても再通知せず、解除後の新しい待ちは再通知します。通知は表示中のページに関係なく、新しい待ちすべてが対象です。
- 通知の結果はレスポンスの `shown` / `reason` を厳密に検証し、固定の分類で画面に表示します。`通知表示済み(Herdr)` は Herdr が表示を受理したと報告したもので、OS への配送成功を保証するものではありません。`通知抑制:<理由>` は Herdr が表示しなかったと報告したもので、理由は `disabled`（通知が無効化されている）、`rate_limited`（頻度制限）、`no_foreground_client`（表示先の前面クライアントがない）、`busy`（表示先が応答できない）のいずれかです。`通知失敗:<理由>` は実行失敗・形の不正な応答・`shown` と `reason` の不整合・error を伴う応答など、成功とも抑制とも断定できない場合です。応答の生出力やエラーメッセージは表示しません。失敗しても自動再試行はしません。
- 「消滅」は、完全に取得できた一覧からペインが消えた場合だけです。取得エラーや形式不正な一覧では消滅・解除にしません。
- 画面の文字列は判定のためにメモリ上で照合した後すぐ破棄し、表示・通知・エラー・ファイルには残しません。資格情報やタスク本文も扱いません。Herdr から受け取るペイン ID 等は許可文字だけを表示し、制御文字を含むものは不正として扱います。
- `herdr agent list` は 10 秒・4MB、画面読み取りは 5 秒・64KB が上限で、診断は固定の分類（timeout など）だけを表示します。

```sh
sh scripts/route.sh watch                     # 現在ペインの workspace を監視（端末が必要）
sh scripts/route.sh watch --workspace wR --once   # 1 回だけ判定して JSON を出力
```

制約:

- 重複通知の抑止は 1 つの監視プロセス内だけです。監視ペインを複数開くと、それぞれが通知します。
- Herdr の判定ルールや画面表示に依存するため、見逃し・誤検知があり得ます。特に、同じ画面のまま次の承認要求へ進んだ場合や、2 秒の間隔より短い待ちは、新しい待ちとして検知・通知されないことがあります。
- 承認候補は Devin の現行 UI 表示に合わせた限定判定です。表示が変わると検知できなくなります。Cursor / Codex は Herdr の構造化状態だけを使います。

## コマンドで使う

```sh
sh scripts/route.sh run implement "認証APIを実装"
sh scripts/route.sh run review "この変更をレビュー"
sh scripts/route.sh run --agent codex "DB設計を調査"
sh scripts/route.sh run --task investigation "不具合の原因を調査"
sh scripts/route.sh run --dry-run review "選択結果だけ確認"
sh scripts/route.sh quota            # 利用枠状態を表示
sh scripts/route.sh quota --refresh  # キャッシュを無視して再取得
```

Herdr 外から実行するときは `--source-pane w1:p1` を指定できます。未指定なら Herdr が返す現在ペインを一度取得します。`--cwd /absolute/path` で作業ディレクトリを指定できます。`--dry-run` は Herdr に接続せず、CLI の存在とポリシー（有効なら利用枠状態も）のみ確認します。本文が `-` で始まる場合は `--` を前置してください。

`--task` を明示した場合、本文先頭の単語がタスク種別名でもタスクとして再解釈しません。`--task` なしで先頭がタスク種別名なら、それを種別として解釈します。

## 選択と設定

| 種別 | 第一候補 | 第二候補 |
| --- | --- | --- |
| implement / bugfix / refactor / general | Cursor | Codex |
| architecture / review / investigation | Codex | Cursor |

明示指定した場合はそのエージェントだけを対象とし、無効・未インストール・枯渇なら理由を示して終了します。別エージェントへの無断変更はしません。自動選択では無効・実行ファイルなし・利用枠枯渇の候補を理由付きでスキップし、次候補へ進みます。本文を外部に送信して分類する処理はありません。

設定の優先順は `--config PATH` → `HERDR_PLUGIN_CONFIG_DIR/config.json` → `~/.config/herdr/plugins/config/local.agent-router/config.json`（`XDG_CONFIG_HOME` 優先）→ 同梱の [config.json](config.json) です。追加依存なしで読み込めるよう、設計案の YAML は JSON に変更しています。未対応の設定項目はエラーにします。

メニューの `s`（または `python3 scripts/router.py settings`）で、エージェント有効化、ルーティングの既定順と種別ごとの優先順位、quota の有効化・`unknownPolicy`・コマンド・TTL を Herdr 内で編集できます。保存はユーザー設定ディレクトリの `config.json` へ行い、既存ファイルが読み込み時から変化・削除されていた場合は上書きせず、破損している場合は編集自体を拒否します。保存内容は厳密検証を通過してから、タイムスタンプ付きのバックアップ（同一秒は連番）を取り、一時ファイル経由で原子的に置き換えます。

```sh
herdr plugin config-dir local.agent-router
# 表示されたディレクトリへ config.json をコピーして編集（手動でも可）
```

## 利用枠（quota）連携

利用枠の取得は Provider 境界に分けてあり、既定は無効です。標準の取得元は外部コマンドで、Pink Pixel の [quota](https://github.com/pinkpixel-dev/quota) プロジェクトの `quota-cli`（Rust 製）に対応します。quota-cli は各 CLI が保存済みの資格情報を読み取り専用で利用し、ルーター自身は認証情報に触れません。加えて任意の内蔵 provider として、macOS の Keychain から Cursor CLI の既存認証を読む経路があります（`cursorKeychain`、既定は無効）。この経路ではルーターの子プロセスが既存の認証を読み取り、メモリ内でだけ使います。認証情報の収集・表示・保存・更新はしません。

```sh
cargo install quota-cli   # prebuilt は Linux/Windows、macOS は cargo ビルド
```

config.json の `quota` セクション（`cursorKeychain` 以外は必須）:

```json
"quota": {
  "enabled": true,
  "command": "quota-cli",
  "ttlSeconds": 300,
  "unknownPolicy": "allow",
  "cursorKeychain": false
}
```

| 項目 | 意味 |
| --- | --- |
| `enabled` | 利用枠連携の有効化。false なら判定せず従来の選択のみ |
| `command` | 利用枠取得コマンド（argv で `usage --json` を実行、25 秒・出力量の上限あり） |
| `ttlSeconds` | キャッシュ有効秒数。0% 窓の reset 経過時は TTL 内でも再取得 |
| `unknownPolicy` | `allow`（既定）: 状態不明でも候補を残す。`deny`: 不明なら候補から除外 |
| `cursorKeychain` | 任意、既定 false。true なら Cursor の利用枠を macOS Keychain の既存認証から取得（後述）。省略した既存設定はそのまま有効 |

状態は `available` / `exhausted` / `unknown` の 3 値です。報告された利用枠のいずれかの窓で残量が 0% なら枯渇として候補から除外します。なお 0% は quota-cli が整数に丸めた値で、0.5% 未満の残量を含み得るため、サービスの厳密な拒否状態とは限りません（境界の見逃しを避ける安全側の判定です）。コマンド不在・未認証・タイムアウト・不正出力・provider 未報告はすべて `unknown` で、推測で枯渇としません。サービス間で残量率の比較は行いません。

キャッシュは `HERDR_PLUGIN_STATE_DIR` / `HERDR_PLUGIN_CONFIG_DIR`（未設定時は `~/.cache/herdr-agent-router`）の `quota-cache.json` に原子的に書き込まれ、取得元（コマンドと追加 provider）・取得時刻・正規化された利用枠情報・provider ごとの失敗理由を保存します（資格情報は保存しません）。取得元の設定が変わったキャッシュ、破損・未来日時のキャッシュは自動で再取得に切り替わり、取得失敗時は unknown です。メニューの `q` → `r`、または `route.sh quota --refresh` で手動更新できます。

### Cursor（macOS Keychain）

macOS の `cursor-agent` は認証を Keychain に保存し、quota-cli が読む `~/.config/cursor/auth.json` を作りません。そのため quota-cli だけでは Cursor は `unknown` です。`cursorKeychain: true`（メニューの `s` → `9`）にすると、ルーターが次の手順で Cursor の利用枠を取得します。Codex は従来どおり quota-cli（`~/.codex/auth.json`）から取得します。

- 取得全体を専用の子プロセス（`scripts/quota.py cursor-worker`）で実行します。ルーター本体は開始から 25 秒で子プロセスを強制終了し、Cursor を unknown にします。子プロセスが返すのは正規化済みの利用枠か分類済みのエラーだけで、トークンは子プロセスの外（argv・出力・ルーター本体）に出ません。
- 子プロセスは `/usr/bin/security find-generic-password -s cursor-access-token -a cursor-user -w` で、Cursor CLI が保存したこの 1 項目だけを読みます。Keychain 全体の列挙はしません。この読み取りは 10 秒・16KB が上限です。
- トークンはメモリ内で 1 回の要求にだけ使い、表示・ログ・キャッシュ・ファイルへの保存はしません。更新（refresh/rotate）もしません。期限切れなら要求せず unknown にします。
- 要求先は quota-cli と同じ `https://cursor.com/api/usage-summary` に固定です。HTTPS 以外・別 host・別ポートは拒否し、リダイレクトは追いません（認証 Cookie が別 host へ送られないようにするため）。HTTP の 10 秒は接続や各読み取りなどソケット操作ごとの上限で、要求全体の上限ではありません。名前解決の遅延や少しずつ届く本文も含めた全体の上限は、上記の 25 秒です。応答本文は 1MB が上限です。
- 正規化は quota-cli と同じで、`individualUsage.plan.totalPercentUsed` を残量 % に変換した単一の `Plan` 窓、reset は `billingCycleEnd` です。
- Keychain 項目なし・ロック・拒否、HTTP 401/403（再サインインが必要）、その他の HTTP 失敗、不正応答はすべて `unknown` です。診断には HTTP ステータスと分類だけを出し、応答本文やヘッダーは出しません。
- 有効時、Cursor の判定は Keychain 経路だけで行い、quota-cli の Cursor 結果は使いません。

注意: Cursor の `Plan` 窓は請求サイクル内のプラン内枠です。実測では、プラン内枠を使い切って `totalPercentUsed` が 100 になった後も、別枠のボーナス利用分が計上されていました。このため `exhausted` は「プラン内枠を使い切った」ことを示し、Cursor が要求を拒否する状態とは限りません。プラン内枠を使い切った Cursor を候補に残したい場合は `cursorKeychain` を無効にしてください。

起動失敗時は作成済みペインを残し、ID を通知します。タイムアウトでも起動済みの可能性があるため、自動再試行や次候補の起動は行いません。例外として、新規シェル初期化中の `agent_pane_busy` は Herdr が起動前に返すエラーのため、同じ候補・同じペインで最大10秒待ちます。CLI の信頼確認・ログイン画面が出た場合はそのペインで対応してください。フォーカス移動のみ失敗した場合は起動成功としてペイン ID を返します。起動待ちの間に Ctrl+C で取り消すと、作成済みのペイン ID（ペイン分割中の取り消しで ID が不明な場合は元ペイン ID と作業ディレクトリ）を表示して終了コード 130 で終わります。タスクが既に動いている可能性があるため、再試行・エージェント切替・ペインの終了は行いません。

## 検証

```sh
python3 -m unittest discover -s tests -v
```

ポリシー、明示指定、候補除外、設定検証、作業ディレクトリ継承、プロンプト保持、起動失敗時の重複実行防止、利用枠の枯渇/不明/キャッシュ/タイムアウト経路を fixture で検証します。外部サービスや実契約には依存しません。

## 既知の制約

- タスク本文をCLI引数に渡すため、起動コマンドやプロセス情報に本文が含まれる。
- タスク本文は一行のみです。Herdr 0.7.5 が `agent start` 引数の制御文字を起動前に拒否するため、改行・タブを含む本文はルーター側でもペイン作成前にエラーになります（空白変換や `agent prompt` 経由の後入力はしません）。
- quota-cli が未取得の provider（未認証等）は unknown であり、枯渇との区別は状態表示で確認できます。
- Linux 実機検証は未実施です。
- 起動後のペインはルーター本体では監視しません。承認待ちの可視化は任意の「承認待ちモニター」を開いている間だけ行います。

参照: [Herdr プラグイン仕様](https://herdr.dev/tui/docs/plugins/)、[CLI リファレンス](https://herdr.dev/tui/docs/cli/)。実装では手元の Herdr 0.7.5 の help と bundled API schema を優先しています。
