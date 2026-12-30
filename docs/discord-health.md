# 稼働異常をDiscordで受け取る

初期状態はオフ。Discordが未設定でもWindowsの点検と復旧は動く。

1. 通知を受け取るDiscordサーバーで「サーバー設定」→「連携サービス」→「ウェブフック」を開き、送信先チャンネルを選んでWebhook URLをコピーする。[Discordの設定手順](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)
2. 運用フォルダーの `scripts\discord_health.cmd` をダブルクリックする。専用画面にURLを貼り付け、チャンネルを確認して「保存して有効化」を押す。URLをチャットやコマンド、Gitに貼らない。
3. 「テスト送信」を押してチャンネルへの到着を確認する。不要になったら「通知を解除」を押す。Discord側のWebhookを失効させるにはDiscordの設定でも削除する。

WebhookはWindowsのユーザーごとに[DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)で暗号化し、ローカルの `%LOCALAPPDATA%\JPX-V1\intraday-discord.dpapi` に保存する。タスクと同じユーザーで設定する。送信はDiscord公式HTTPSエンドポイント限定。転送とメンションを無効にする。

## 通知の対象と限界

[定時点検](intraday-health.md)時に、ツール停止、楽天RSSの取得異常、ローカル版のカブコムの入力待ち・認証異常・板停止、点検不能、WindowsのDHCP拒否を確認する。kabuステーションの当日通信ログが利用できれば、点検の間に起きた短い切断も検出する。切断した通信系統がすべて再接続したときに通信復旧を通知する。アプリのログ書式変更や遅延、当日ログの欠損で検出できない場合がある。個別のAPI応答や売買状況は送らない。メッセージには日本時間、対象名と定型文だけを含める。手動停止中は対象の復旧を判定しない。

寄付前はペーパー判定と対象板の未確認も定型文で通知する。08:45の再確認と08:55の至急確認は、その時点で未解消のものだけ各枠1回。これ以外は同じ異常の重複通知を抑え、点検で正常を確認した時に復旧を通知する。点検中の復旧は一通にまとめる。DHCP拒否は前回点検以降の最終発生時刻を通知する。これはWindowsのイベントであり、原因機器の特定や回線の復旧判定は行わない。

[Discordから送信成功の応答を待ち](https://docs.discord.com/developers/resources/webhook#execute-webhook)、通信失敗時は当日の次回点検で再試行する。[送信制限](https://docs.discord.com/developers/topics/rate-limits)の待機時間を守る。応答を受け取れなかった場合に重複する可能性がある。終業後への繰り越しはない。送信結果は `data/intraday-health/alerts/YYYY-MM-DD.json` の `state` と `pending` に残る。PCの停止・スリープ、タスク自体の停止中は通知できない。
