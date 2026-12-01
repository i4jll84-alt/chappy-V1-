# 2026年12月1日までのカブコム板の再検証

当時の取得・試験の版はGit履歴に保存している。元の板はローカルの `data/mufg-panel/research.sqlite` にあり、`samples` には応答原本・受信時刻・品質が、`levels` には当時観測した価格と数量がある。単独の接続確認記録と研究パネルの観測には異なる取得範囲があるため、出典と日付を合わせて照合する。

板口座の各営業日の `decision.json` と `close.json` は `data/plan-forward/accounts/<口座ID>/sessions/` に保存される。過去の模擬約定は `execution_model`、`execution_evidence` の標本番号・SHA-256と当時の原本を照合する。[フォワードの約定条件](forward-plans.md)

カブコムでの板取得は終了した。APIに必要なProfessionalプランの初回適用は翌々月第1営業日までで、通常の継続には信用または先物・オプション口座の開設と、所定期間中の対象取引1回以上の実約定が必要。模擬売買はその実績に含まれない。Premiumには別の適用条件がある。[三菱UFJ eスマート証券の利用条件](https://kabu.com/tool/kabustation/default.html)
