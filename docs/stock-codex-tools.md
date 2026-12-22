# 個別株V1のCodex分析環境

## 使い始める

OneDrive外の運用V1で新しい会話を開く。J-Quantsの仕様確認と独立監査を含む8スキルは
[プロジェクトのスキル](../.agents/skills/)に置く。既存6件の生成・検査手順は
[引き継ぎ](current-context.md)を参照。追加2件は生成スクリプトの更新対象外。

WindowsのローカルV1で、Codex CLIと既存のPython環境を使う。次の各行は独立した起動例。
1行目はV1の読み取り用MCPを有効にし、J-Quants MCPを無効にする。
2行目はJ-QuantsのリモートMCPも有効にする。Codex本体や他の連携の通信設定は変更しない。

```powershell
.\.venv\Scripts\python.exe -I -B -X utf8 scripts\start_stock_codex.py
.\.venv\Scripts\python.exe -I -B -X utf8 scripts\start_stock_codex.py --jquants
```

[起動スクリプト](../scripts/start_stock_codex.py)は指定したCodexセッションだけに
設定を渡し、プロジェクトの信頼設定や認証情報を書き換えない。通常起動でのプロジェクト設定の
読み込みには、対象フォルダをCodexで信頼する必要がある。信頼するとフックや実行ポリシーも
読み込み対象になる。PC固有の `.codex/config.toml` はGitに含めない。

## 用途と権限

1. Dataが利用可能な場合、既存6スキルからデータ品質、検算、損益要因の分析手順を参照する。
   使えない場合も同じ観点でローカル照合を続ける。
2. `$jquants-cli-usage` は[公式CLI v1.6.0](https://github.com/J-Quants/jquants-cli/tree/v1.6.0)
   のMITライセンス付きスキルを基にV1の注意事項を追加した。CLI本体とその認証は別途必要。
   実行制限がある環境では仕様確認に使い、OSの制限を解除しない。
3. [公式J-Quants MCP](https://jpx-jquants.com/ja/spec/mcp-server)はOAuth認証を使う。
   一覧、スキーマ、個別株分析、株式日足の4機能に制限する。問い合わせ条件は提供元に送られる。
   取得・分析では契約範囲とAPI残枠を確認し、定時処理を優先する。新たな取得で過去の受領履歴を補わない。
4. [OpenAI Public Equity Investing](https://openai.com/business/plugins/public-equity-investing/)
   は決算比較や企業調査の補助に使う。第三者データの接続、契約、追加費用は別に確認する。
   ローカルの非公開資料や口座情報を外部データサービスに渡さない。
5. [V1 MCP](../scripts/v1_stock_mcp.py) はローカルの保存記録を標準入出力経由で読み取る。
   任意のSQL、パス、実注文、データ更新の機能はない。呼び出し結果はCodexの会話で扱われる。
   2つのMCPはツール実行時に承認を求める設定とする。
6. `$jp-research-audit` に「保存済みの比較について、棄却した候補、保留期間、費用、
   有意性を独立に監査して」と依頼する。新しい検証実行や戦略の採用を含めない。

## V1 MCPの読み取り範囲

| 機能 | 確認できる範囲 |
|---|---|
| `get_data_coverage` | 日足の受領状況。最長366暦日。休場日と未受領は別途照合する |
| `get_market_snapshot` | 指定時点までに受領・検証済みの日足から始終値の変化率と値幅を計算 |
| `get_orderbook` | 当日の指定時点以前の受信板。UTCと日本時間の受信時刻を比較し、鮮度とスプレッドを返す。約定可能性は未確認 |
| `get_supply_demand` | 日証金の保存済み履歴。過去時点での利用可否は未確認 |
| `get_disclosures` | 提出日別の開示文書の記録件数。本文を返さない |
| `get_plan_status` | ペーパー口座の保存状態とSTOPの有無。定例照会で使う最新確認は別途実施 |
| `get_trade_history` | 保存済みレポートの期間別の仮想決済集計。履歴不足は未確定 |
| `compare_strategies` | 最新レポートの口座別の開始来成績。開始日と確定範囲を確認して比較する |
| `audit_backtest` | [既存の監査要約](../.agents/skills/jp-research-audit/references/manifest.md)の申告とHolm法による棄却数。元系列とp値は未再計算 |

時点はUTCオフセット付きのISO 8601、日付は `YYYY-MM-DD`、銘柄は英字を含め4文字で指定する。
未受領、板の片側欠如、未確定、エラーをゼロとして扱わない。MCPは運用処理を起動しない。
本番環境のデータや認証を必要としないテストは `tests/test_stock_skills.py` と
`tests/test_v1_stock_mcp.py` にある。
