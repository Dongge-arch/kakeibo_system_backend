# Home Server の家計簿 API

2026-12-05／更新：Codex

## Home Server 本番

- 公開 URL は `https://kakeibo.donghomesys.dpdns.org/`。既存 Tunnel と Cloudflare Access を使い、回環ポート 18740 の `home-kakeibo-production.service` が React と API を提供する。オリジンでも Access の署名を検証する。
- `KAKEIBO_HOME_PRODUCTION_DIR` を設定した本番モードは、Unix socket 経由の `kakeibo_home_production` DB と同名ロールだけを許可する。環境設定は `~/.local/state/home-kakeibo-production/production.env`（0600）。接続先を AWS または Neon に変更しない。
- 本番バックエンドは `~/.local/share/home-kakeibo-production/current`、React は同階層の `frontend` でバージョンを指定する。検証 API と公開スナップショットの設定は分離する。
- AI 原画像はローカルディスク、解析ジョブは PostgreSQL に保存し、`home-kakeibo-production-worker.service` を使う。Gmail 等の外部連携や旧 Armbian バッチは本番 DB に切り替えていない。
- `home-kakeibo-production-backup.timer` は日本時間 04:30 に DB・原画像・店舗画像を NAS へ暗号化保存する。起動確認時は `systemctl --user start home-kakeibo-production-backup.service` とユニットの `Result` を確認する。復旧鍵は NAS に同梱しない。
- 公開側を切り戻す場合は本番 Web とワーカーを停止・無効化し、`home-kakeibo-public-snapshot.service` を再度有効化・起動する。本番 DB を削除・再初期化せず、発生した新規書込みを保持する。

## 検証用 API

- SAM の `template.yaml` にある HTTP メソッドとパスを読み取り、`gateway.PILOT_HANDLERS` 内の Lambda ハンドラーを実行する。SQL や業務ルールは複製しない。
- 配備先は `127.0.0.1:18746`。公開 Tunnel や CloudFront へはつながない。AWS 側の接続先とスケジュールも維持する。
- PostgreSQL は `kakeibo_home_api_staging`。移行済みのスナップショットとは別の DB を復元し、専用の非管理者 DB ロールへ所有権を渡す。ロールは検証 DB の Unix socket peer マッピングに限定する。
- AWS の既存 API キー・JWT 鍵や認証情報は取り込まない。状態ディレクトリに生成する別の鍵と `KAKEIBO_DATABASE_INITIALIZE=false` を使用する。環境ファイルは Git に追加しない。
- 小票、分類、ダッシュボード、予算、収入、定期支出、アカウントの許可対象を同じ API 契約で提供する。AI・S3・SQS、Gmail、外部連携、定期実行、キッチン・育児は対象外。

## 起動

1. AWS バックエンドの確定コミットから `template.yaml`、`src/`、`lambda_api/`、`deploy/home_api/` を配布する。稼働リリースは `~/.local/share/home-kakeibo-api-staging/current` で指定する。
2. 同ディレクトリ階層に独立の `.venv` を作成し、`pip install -r deploy/home_api/requirements.txt` を実行する。
3. `~/.local/state/home-kakeibo-api-staging/app.env` を権限 0600 で準備する。サーバー側の専用ユーザー・Unix socket・検証 DB 名を `KAKEIBO_DATABASE_URL` に設定し、検証専用の API キーと JWT 鍵を入れる。
4. `home-kakeibo-api-staging.service` を `~/.config/systemd/user/` へ配置し、`systemctl --user daemon-reload`、`systemctl --user enable --now home-kakeibo-api-staging.service` を実行する。停止時はこのユニットだけを対象にする。
5. `curl -f http://127.0.0.1:18746/healthz` で DB 接続を確認する。業務スモークは専用の合成アカウントで実行し、既存アカウントの明細は読み書きしない。

正式公開の前に既存認証のパスワード保存形式、書込み停止と最終データ反映、公開ルート認証、ログ、外部サービス接続を検証する。

## 移行スナップショットの参照

`home-kakeibo-api-snapshot.service` は Unix socket 限定の非管理者ロールで移行済み DB を参照する。書き込みルートと実行時マイグレーションは無効。公開ルートや LAN プレビューには設定しない。回環 `127.0.0.1:18747` の `/healthz` は、読み取り専用トランザクションであることも確認する。業務には専用 API キーおよび既存の JWT 検証を適用する。
