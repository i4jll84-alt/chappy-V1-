# 既存の検証要約を照合する

V1直下の `data/offline-verification/stock-audit/<study>.json` が対象。
`study` は先頭が英小文字か数字、続きは同じ文字種とハイフン、アンダースコアで全長48文字以内。
ツールには `{"study":"demo"}` の形で名前だけを渡す。以下は架空の単一候補の入力例。

```json
{
  "study": "demo",
  "candidate_ids": ["a"],
  "alpha": 0.05,
  "preregistered": true,
  "holdout_reused": false,
  "point_in_time_verified": true,
  "all_periods_included": true,
  "trials": [{
    "id": "a",
    "status": "complete",
    "slippage_bps_per_side": 10,
    "fees_once": true,
    "margin_interest": "not_applicable",
    "paired_out_of_sample": true,
    "serial_dependence_accounted": true,
    "p_value": 0.24
  }]
}
```

- `candidate_ids` は検定群の全IDを重複なく含める。要約には中断行も残し、`status` を
  `stopped` 等とする。適用する金利を1回計上した場合は `margin_interest` に `once` を使う。
- 申告が裏付けられない項目に真を入れない。`p_value` は未補正の値。未算出なら null とする。
- `review_required` は要確認。`flags` に理由別の件数を返し、Holm棄却数は null となる。
  `summary_checked` は要約の形式・申告条件と補正件数を確認した段階。実証には原本との照合が必要。
  存在しない、壊れた、または識別子が不正な入力はエラーとなる。
