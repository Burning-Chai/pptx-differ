# デプロイ手順

公開サービス（https://pptx-differ.yanou.uk）の構築手順。上から順に実行する。

```
ブラウザ ─HTTPS→ Cloudflare Workers（pptx-differ.yanou.uk）─→ Cloud Run（HTTP/2）
                  └ Host の書き換え・秘密ヘッダの付与
```

## 0. 準備

必要なもの：`gcloud` CLI、Node.js（`npx wrangler` 用）、GitHub と Cloudflare のアカウント、このサービス専用の Google Cloud 課金アカウント（費用の把握と、ほかのプロジェクトとの切り分けのため）。

会社などほかの用途の gcloud 設定と混ざらないよう、専用の設定を作ってログインする：`gcloud config configurations create pptx-differ && gcloud auth login`

以降のコマンドで使う値（`PROJECT_ID` は世界で一意。ぶつかったら末尾に数字を付ける）：

```bash
export PROJECT_ID=pptx-differ
export REGION=asia-northeast1
export REPO=Burning-Chai/pptx-differ
export BILLING_ACCOUNT=XXXXXX-XXXXXX-XXXXXX   # gcloud billing accounts list で確認
```

## 1. Google Cloud プロジェクト

```bash
gcloud projects create "$PROJECT_ID"
gcloud billing projects link "$PROJECT_ID" --billing-account="$BILLING_ACCOUNT"
gcloud config set project "$PROJECT_ID"
export PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')

gcloud services enable run.googleapis.com artifactregistry.googleapis.com firestore.googleapis.com \
  secretmanager.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  cloudfunctions.googleapis.com cloudbuild.googleapis.com eventarc.googleapis.com pubsub.googleapis.com \
  cloudscheduler.googleapis.com billingbudgets.googleapis.com cloudresourcemanager.googleapis.com
```

### Artifact Registry（イメージ置き場）

イメージは LibreOffice 込みで約1GB。無料枠は0.5GBまでなので、古いイメージは自動で消す。

```bash
gcloud artifacts repositories create pptx-differ --repository-format=docker --location="$REGION"
cat > /tmp/cleanup.json <<'EOF'
[
  {"name": "keep-recent", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 2}},
  {"name": "delete-old", "action": {"type": "Delete"}, "condition": {"olderThan": "1d"}}
]
EOF
gcloud artifacts repositories set-cleanup-policies pptx-differ --location="$REGION" \
  --policy=/tmp/cleanup.json --no-dry-run
```

### Firestore（送信量の集計値だけを保存）

```bash
gcloud firestore databases create --location="$REGION" --type=firestore-native
```

## 2. サービスアカウント

| アカウント | 用途 | 権限 |
|---|---|---|
| `pptx-run` | Cloud Run の実行 | Firestore の読み書き、3つのシークレットの読み取り |
| `pptx-deploy` | GitHub Actions からのデプロイ | Cloud Run の管理、イメージの push、`pptx-run` として実行 |
| `pptx-snapshot` | 本番構成のスナップショット | 読み取りのみ |
| `pptx-budget` | 予算超過時の自動停止（関数とトリガーの両方） | Cloud Run の更新、`pptx-run` として実行、イメージの読み取り、イベントの受信 |

```bash
for sa in pptx-run pptx-deploy pptx-snapshot pptx-budget; do
  gcloud iam service-accounts create "$sa"
done
sa() { echo "$1@$PROJECT_ID.iam.gserviceaccount.com"; }

gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-run)" --role=roles/datastore.user

gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-deploy)" --role=roles/run.admin
gcloud artifacts repositories add-iam-policy-binding pptx-differ --location="$REGION" \
  --member="serviceAccount:$(sa pptx-deploy)" --role=roles/artifactregistry.writer

gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-snapshot)" --role=roles/run.viewer
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-snapshot)" --role=roles/iam.securityReviewer

gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-budget)" --role=roles/run.developer
# トリガー（Pub/Sub → 関数）を pptx-budget で動かすための権限
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-budget)" --role=roles/serviceusage.serviceUsageConsumer
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(sa pptx-budget)" --role=roles/eventarc.eventReceiver
# サービスを更新すると同じイメージで新しいリビジョンを作るため、イメージの読み取りが必要
gcloud artifacts repositories add-iam-policy-binding pptx-differ --location="$REGION" \
  --member="serviceAccount:$(sa pptx-budget)" --role=roles/artifactregistry.reader

# デプロイと自動停止は、新しいリビジョンを pptx-run として動かすため actAs が必要
for who in pptx-deploy pptx-budget; do
  gcloud iam service-accounts add-iam-policy-binding "$(sa pptx-run)" \
    --member="serviceAccount:$(sa $who)" --role=roles/iam.serviceAccountUser
done
```

## 3. シークレット

改行が混ざると秘密ヘッダの照合に失敗するので、`tr -d '\n'` で取り除く。

Turnstile の secret key は、先に Cloudflare ダッシュボードの「Turnstile → ウィジェットを追加」で作る（ホスト名 `pptx-differ.yanou.uk`、モードは「マネージド」）。site key は手順5で GitHub に登録する。

```bash
openssl rand -hex 32 | tr -d '\n' | gcloud secrets create origin-secret --data-file=-
openssl rand -hex 32 | tr -d '\n' | gcloud secrets create cookie-key --data-file=-
printf '%s' '<Turnstile の secret key>' | gcloud secrets create turnstile-secret --data-file=-

for s in origin-secret cookie-key turnstile-secret; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:$(sa pptx-run)" \
    --role=roles/secretmanager.secretAccessor
done
```

## 4. Workload Identity Federation（GitHub Actions からの認証）

**このリポジトリの `main` ブランチからの実行だけ**を認証する。fork や他のブランチからはデプロイできない。

```bash
gcloud iam workload-identity-pools create github --location=global
gcloud iam workload-identity-pools providers create-oidc github-actions \
  --location=global --workload-identity-pool=github \
  --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
  --attribute-condition="assertion.repository=='$REPO' && assertion.ref=='refs/heads/main'"

# 作成直後は反映に時間がかかり、次の紐付けが PERMISSION_DENIED になることがある. ACTIVE になるまで待つ
until gcloud iam workload-identity-pools providers describe github-actions --location=global \
  --workload-identity-pool=github --format='value(state)' 2>/dev/null | grep -q ACTIVE; do sleep 20; done

for who in pptx-deploy pptx-snapshot; do
  gcloud iam service-accounts add-iam-policy-binding "$(sa $who)" --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/attribute.repository/$REPO"
done

echo "GCP_WIF_PROVIDER=projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/providers/github-actions"
```

## 5. GitHub リポジトリと初回デプロイ

1. GitHub で公開リポジトリ `Burning-Chai/pptx-differ` を作る（README や LICENSE は追加しない）
2. **Settings → Secrets and variables → Actions → Variables** に登録する（どれも秘密ではない）

   | 名前 | 値 |
   |---|---|
   | `GCP_PROJECT_ID` | `$PROJECT_ID` |
   | `GCP_WIF_PROVIDER` | 手順4の最後に表示された値 |
   | `GCP_DEPLOY_SA` | `pptx-deploy@<PROJECT_ID>.iam.gserviceaccount.com` |
   | `GCP_SNAPSHOT_SA` | `pptx-snapshot@<PROJECT_ID>.iam.gserviceaccount.com` |
   | `TURNSTILE_SITEKEY` | Turnstile の site key |

3. **Settings → Actions → General**：「Fork pull request workflows from outside collaborators」を「Require approval for all external contributors」にする
4. **Settings → Rules → Rulesets**：`main` を対象に「Restrict deletions」「Block force pushes」を有効にする
5. push する。`deploy` ワークフローが走り、テスト → ビルド → Cloud Run へのデプロイまで行う

   ```bash
   git remote add origin "https://github.com/$REPO.git"
   git push -u origin main
   ```

6. Cloud Run の URL を確認する（手順6で使う）

   ```bash
   gcloud run services describe pptx-differ --region="$REGION" --format='value(status.url)'
   ```

## 6. Cloudflare Workers（独自ドメインと中継）

1. `cloudflare/wrangler.toml` の `ORIGIN_URL` を、手順5で確認した URL に書き換えてコミットする
2. デプロイする（独自ドメインの DNS レコードは自動で作られる）

   ```bash
   cd cloudflare
   npx wrangler login
   gcloud secrets versions access latest --secret=origin-secret | npx wrangler secret put ORIGIN_SECRET
   npx wrangler deploy
   ```

## 7. 予算と自動停止（月500円）

アプリ側の上限（1日700MB、月20GiB）が主で、こちらは最後の砦。予算の通知は数時間遅れることがある。

```bash
gcloud pubsub topics create budget-alerts

# 予算: 50%・90% で請求先の管理者にメール、100% で自動停止
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT" --display-name=pptx-differ --billing-project="$PROJECT_ID" \
  --budget-amount=500JPY --filter-projects="projects/$PROJECT_ID" \
  --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
  --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/budget-alerts"

# 自動停止の関数（ops/budget-guard）
gcloud functions deploy budget-guard --gen2 --region="$REGION" --runtime=python312 \
  --source=ops/budget-guard --entry-point=handle --trigger-topic=budget-alerts \
  --service-account="$(sa pptx-budget)" --trigger-service-account="$(sa pptx-budget)" --max-instances=1 \
  --set-env-vars="SERVICE_NAME=projects/$PROJECT_ID/locations/$REGION/services/pptx-differ"
gcloud functions add-invoker-policy-binding budget-guard --region="$REGION" --member="serviceAccount:$(sa pptx-budget)"

# 毎月1日 0:05（日本時間）に再開
gcloud scheduler jobs create pubsub pptx-resume --location="$REGION" \
  --schedule="5 0 1 * *" --time-zone=Asia/Tokyo --topic=budget-alerts --message-body='{"resume": true}'
```

- 予算の通貨は課金アカウントの通貨に合わせる（日本の課金アカウントなら JPY）
- 予算の作成で課金の API の利用先を聞かれたら `--billing-project="$PROJECT_ID"` を付ける

## 8. 公開前の確認

| 確認すること | 方法 | 期待する結果 |
|---|---|---|
| run.app への直接アクセスを拒否する | `curl -s -o /dev/null -w '%{http_code}' <Cloud Run の URL>/` | `403` |
| 人間確認 | ブラウザで https://pptx-differ.yanou.uk を開く | Turnstile のページ → トップ |
| CSP | `curl -sI https://pptx-differ.yanou.uk/about \| grep -i content-security` | `script-src` に外部ドメインがない |
| 動いているコード | `curl https://pptx-differ.yanou.uk/version` | deploy ワークフローのサマリーの commit・image と一致 |
| 比較と集計 | 実際に比較し、Firestore コンソールで `usage/<YYYY-MM>` を見る | `total` と `dNN` に送信バイト数が入る（中身やファイル名はない） |
| 自動停止 | `gcloud pubsub topics publish budget-alerts --message='{"costAmount": 600, "budgetAmount": 500}'` | 1〜2分後に「停止中」ページになる |
| 再開 | `gcloud pubsub topics publish budget-alerts --message='{"resume": true}'` | 元に戻る |
| スナップショット | GitHub の Actions で `snapshot` を手動実行 | サマリーに構成が出る。**個人のメールアドレスが出ていない** |
| ログ | Cloud Logging で Cloud Run のリクエストログを見る | 利用者の IP が残っていないか確認する（残っていれば、リクエストログを除外するフィルタを作る） |

## 9. 公開後

- GitHub Sponsors の審査が通ったら、`.github/FUNDING.yml` に `github: Burning-Chai` を書く
- 費用は、Cloud Billing のレポートで月に1回確認する
- 今月の使用額は、budget-guard のログでも確認できる（予算通知が届くたびに出す。課金データの反映は半日〜1日遅れる。ログにだけ出て、利用者には見えない）

  ```bash
  gcloud functions logs read budget-guard --region="$REGION" --limit=20 | grep 使用額
  # 例: 今月の使用額 0.04 / 予算 500.0 JPY
  ```
