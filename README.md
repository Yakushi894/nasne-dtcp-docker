# nasne-dtcp-docker

Sony のネットワークレコーダー **nasne** に録画した番組を、DTCP-IP 経由で PC / NAS に救出（ダビング）するための Docker キットです。
DTCP-IP の処理には [pydtcpip](https://github.com/tsukumijima/pydtcpip) を利用しており、操作は Web GUI（ポート **8580**）からボタン＋ログ表示で行えます。コマンドライン版（CLI）も同梱しています。

## ⚠️ 最重要：暗号化キー（credentials.env）は含まれていません

DTCP-IP の認証に必要な **機器証明書と秘密鍵（ファイル名 `credentials.env`）は、本リポジトリには含まれていません**。
証明書・秘密鍵は各自で入手し、`data/credentials.env` に配置してください。本リポジトリでは入手方法・入手支援・共有は扱いません。

ファイル形式（pydtcpip の仕様）：

```ini
PYDTCPIP_CERTIFICATE=<機器証明書 88バイトを16進数で表した176桁>
PYDTCPIP_PRIVATE_KEY=<機器ごとの秘密鍵 20バイトを16進数で表した40桁>
```

- 配置場所：`data/credentials.env`
- パーミッションは `chmod 600` を推奨します
- 雛形として `data/credentials.env.example`（プレースホルダのみ）を置いています

## できること（Web GUI）

- **discover**：同一 LAN 内の nasne を自動検出
- **番組一覧**：録画タイトル・日時・コピー制御情報の表示
- **Stream 保存**：番組を `.m2ts` として保存。**コピー回数は消費しません**（まず試すならこちら）
- **Move**：nasne 側のコピーを消費して移動します（後述の警告を必ず読んでください）
- **credentials 総当たり特定**：候補ファイルの中から、自分の nasne で認証が通るものを自動で特定

## 前提

- nasne と同一 LAN で動く Linux ホスト（Synology NAS の Container Manager での利用を想定・検証済み）
- Docker / Docker Compose
- **host ネットワークが必須です**。SSDP/DLNA の発見はマルチキャスト（UDP 1900）と UDP/TCP 57000 を使うため、bridge ネットワークでは nasne が見つかりません
- ファイアウォールで UDP 1900、UDP/TCP 57000 の疎通が必要です

## クイックスタート（Synology Container Manager）

公開イメージ `yuichi894/nasne-dtcp-gui` を pull するだけの構成です（`docker-compose.gui.synology.yml` を使用）。

1. NAS 上に設置フォルダを作り、`docker-compose.gui.synology.yml` を `docker-compose.yml` という名前で置く（中のパス `/volume1/docker/nasne-dtcp/` は設置場所に合わせて書き換える）
2. フォルダ構成を用意する：

   ```text
   nasne-dtcp/
   ├── docker-compose.yml
   ├── .env                  # GUI_TOKEN を書く（任意。次項参照）
   ├── data/
   │   ├── credentials.env   # 自分で入手した証明書・秘密鍵（chmod 600）
   │   └── candidates/       # 総当たり特定に使う候補ファイル置き場（任意）
   └── recordings/           # 救出先（.m2ts がここに保存される）
   ```

3. Container Manager でプロジェクトを作成して起動する
   - **実行コマンド欄は空で構いません**（イメージの既定コマンドで Web サーバーが起動します）
4. ブラウザで `http://<NASのIP>:8580/` を開く

ボリュームの割り当ては次の2つだけです。

| ホスト側 | コンテナ側 | 用途 |
|---|---|---|
| `data/` | `/data` | `credentials.env`、`candidates/`、SRM（`srm.bin`、自動保存）、ジョブ履歴（`jobs/`） |
| `recordings/` | `/out` | 救出した `.m2ts`（＋`.xml`／`.metadata.json`）の書き出し先 |

`/data` は読み書き可能でマウントしてください（読み取り専用だと SRM の保存に失敗します）。

### GUI_TOKEN（ログイン認証）

プロジェクトフォルダの `.env`（`data/credentials.env` とは**別物**です）に

```ini
GUI_TOKEN=<好きなトークン文字列>
```

と書くと、Web GUI へのログインが必須になります。空の場合は無認証で開きます（画面に警告が出ます）。家庭内 LAN の外から到達できる環境では必ず設定してください。

## 使い方

### 番組一覧 → Stream 保存（推奨）

1. 機器一覧から nasne を選ぶと番組一覧が表示されます
2. 番組を選んで「Stream保存」を押すと、`/out`（`recordings/`）に保存されます
3. Stream はコピー回数を消費しないので、動作確認や通常の救出はこちらを使ってください

### Move（警告）

Move は nasne 側の **コピー回数を1回消費** し、最後の Move では **nasne 側の元番組が削除** されます。GUI では確認チェックを入れないと実行できません。取り返しがつかない操作なので、まず Stream で試してから使ってください。

### credentials 総当たり特定

`credentials.env` の候補が複数あって、どれが自分の nasne で通るか分からない場合に使います。

1. 候補ファイル（`*.env`）を `data/candidates/` に置く（ファイル名は `credentials.01.env` のような番号付きでも構いません）
2. GUI の設定画面で対象機器を選び「総当たり特定」を実行する
3. 判定は **pydtcpip CLI の実 Stream** で行います（候補を一時的に `credentials.env` として配置し、復号データが流れ始めたら成功）。認証が通った候補が自動で `data/credentials.env` に採用されます。全滅の場合は `credentials.env` を変更しません
4. 候補ファイルの追加・入れ替えにコンテナの再起動は不要です（画面を開くたび・ジョブ開始時に読み直します）

## GUI 1.0.6 の機能

- **ジョブの永続化**：ジョブの履歴とログを `/data/jobs/` に保存します。ブラウザを閉じてもジョブはサーバー側で継続し、コンテナを再起動しても履歴・ログは復元されます（再起動時点で実行中だったジョブは「中断」と表示され、自動再実行はしません）
- **総当たりの再開**：候補ごとの判定結果を `/data/credtest_progress.json` に記録し、再実行時は NG 済みの候補をスキップして続きから再開します。候補フォルダの中身や対象機器が変わると進捗は自動リセットされます。設定画面から手動リセットもできます
- **転送進捗表示**：Stream／Move の実行中、ジョブ画面に「受信 MB・転送速度（MB/s）・経過時間・進捗率（総サイズが分かる場合）」をライブ表示します
- **一括ダウンロード**：番組一覧のチェックボックスで選んだ番組、または全番組を、Stream 方式で1本ずつ順番に保存できます（一括 Move はありません）。保存先に同名・同サイズのファイルがある番組は「スキップ（取得済み）」と表示して飛ばし、同名でサイズが異なる場合は連番ファイルで保存します。1本失敗しても次へ進み、最後に成功／スキップ／失敗の本数を表示します。中断した場合は、ボタンを押し直せば取得済みスキップにより実質的に続きから再開できます
- **シリーズ寄せとフォルダ分け**：タイトルから話数・日付などの「回ごとの部分」を落としたシリーズ名で番組をグループ表示できます（タイトル文字列ベースの推定のため、表記ゆれは寄せきれないことがあります）。シリーズ単位の一括DLや「シリーズフォルダに分ける」オプションでは、書き出し先に `<シリーズ名>/` フォルダを作ってその中に保存します
- **割り当て元の表示**：設定画面に `/data` と書き出し先の割り当て元（ホスト側パス）を表示します（取得できない場合は「不明」）

## CLI 版について

`Dockerfile` / `docker-compose.yml` の `nasne` サービスが CLI 版です（ENTRYPOINT が `pydtcpip --data-dir /data`）。Container Manager の実行コマンド欄にはサブコマンドだけ（例：`discover`）を入力してください。CLI 版の公開イメージは現在ありません。各自でビルドして使ってください。

## ハマりどころ

- `discover` で何も出ない場合はほぼネットワークの問題です。bridge ネットワークになっていないか、NAS と nasne が同一 LAN か、UDP 1900 / UDP・TCP 57000 が塞がれていないかを確認してください
- 認証エラーが出る場合は、`data/credentials.env` の桁数（証明書176桁／秘密鍵40桁）と、余分な空白・改行を確認してください
- pydtcpip に `--version` オプションはありません。版は `pip show pydtcpip` で確認できます

## セキュリティについて

- 証明書・秘密鍵の **値は、GUI 画面・ジョブログ・進捗ファイルのいずれにも表示・記録されない** 設計です（設定画面に出るのは有無と桁数だけです）
- `credentials.env` と候補ファイルは暗号化キーそのものです。各自で厳重に管理し、公開リポジトリや共有フォルダに絶対に置かないでください（本リポジトリの `.gitignore` でも混入を防止しています）
- GUI_TOKEN を設定した場合、その値も同様に管理してください

## 検証実績

- 本番：Synology DS1621（Container Manager）＋ 実機 nasne で、discover・番組一覧・credentials 特定・Stream 保存の一連の動作を確認（2026-12-03）
- 開発検証：Docker 24.0.2 環境でイメージのビルド、GUI の認証・永続化・再開・進捗表示を検証

## クレジット・ライセンス

- 本キットは [pydtcpip](https://github.com/tsukumijima/pydtcpip)（MIT License）を利用しています。pydtcpip 本体は同梱しておらず、Docker イメージのビルド時に pip でインストールされます
- 本キット自体のライセンスは MIT License です（[LICENSE](LICENSE) を参照）
- nasne はソニー・インタラクティブエンタテインメントの商標です。本キットは非公式の個人プロジェクトであり、各社とは関係ありません
