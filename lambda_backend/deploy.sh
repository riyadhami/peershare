#!/usr/bin/env bash
# Provisions the AWS side of peershare: a private S3 bucket (signed-URL access
# only, HTTPS only, objects deleted after their share expires), an IAM role,
# the Lambda function, and an API Gateway HTTP API in front of it, each locked
# to the site at SITE_URL and capped so that cost follows real use.
#
# Usage:  SITE_URL=https://your-site.vercel.app [BUDGET_EMAIL=you@example.com] ./deploy.sh
#
# Safe to re-run: each step checks whether its resource already exists
# before creating it, and the function code is always re-uploaded.
set -euo pipefail
export AWS_PAGER=""

# The site allowed to use the API and S3 from a browser, e.g. https://peershare.vercel.app
SITE_URL="${SITE_URL:-}"
REGION="${AWS_REGION:-us-east-1}"
FUNCTION_NAME="${FUNCTION_NAME:-peershare-backend}"
ROLE_NAME="${ROLE_NAME:-peershare-lambda-role}"
API_NAME="${API_NAME:-peershare-api}"
# Upload limits, passed to the function.
MAX_UPLOAD_MB="${MAX_UPLOAD_MB:-100}"
MAX_FILES="${MAX_FILES:-20}"
SHARE_TTL_HOURS="${SHARE_TTL_HOURS:-24}"
# Cost caps: totals per UTC day across all users. Kept low on purpose.
MAX_DAILY_UPLOAD_GB="${MAX_DAILY_UPLOAD_GB:-1}"
MAX_DAILY_DOWNLOAD_GB="${MAX_DAILY_DOWNLOAD_GB:-2}"
MAX_DAILY_SHARES="${MAX_DAILY_SHARES:-50}"
MAX_DAILY_DOWNLOADS="${MAX_DAILY_DOWNLOADS:-200}"
# The same per visitor (by IP address), so one person cannot use up the day for all.
MAX_VISITOR_DAILY_UPLOAD_MB="${MAX_VISITOR_DAILY_UPLOAD_MB:-250}"
MAX_VISITOR_DAILY_DOWNLOAD_MB="${MAX_VISITOR_DAILY_DOWNLOAD_MB:-500}"
MAX_VISITOR_DAILY_SHARES="${MAX_VISITOR_DAILY_SHARES:-10}"
MAX_VISITOR_DAILY_DOWNLOADS="${MAX_VISITOR_DAILY_DOWNLOADS:-40}"
# API Gateway throttling for all callers together: requests per second, and burst.
THROTTLE_RATE="${THROTTLE_RATE:-2}"
THROTTLE_BURST="${THROTTLE_BURST:-5}"
# Lambda: copies that may run at once, seconds per request, memory, days logs are kept.
LAMBDA_CONCURRENCY="${LAMBDA_CONCURRENCY:-3}"
LAMBDA_TIMEOUT="${LAMBDA_TIMEOUT:-5}"
LAMBDA_MEMORY_MB="${LAMBDA_MEMORY_MB:-128}"
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-3}"
# Optional: email an alert when the month's AWS bill heads past BUDGET_USD.
BUDGET_EMAIL="${BUDGET_EMAIL:-}"
BUDGET_USD="${BUDGET_USD:-1}"

SITE_URL="${SITE_URL%/}"
if ! [[ "$SITE_URL" =~ ^https://[A-Za-z0-9.-]+$ || "$SITE_URL" =~ ^http://localhost(:[0-9]+)?$ ]]; then
  echo "Set SITE_URL to your site's address, e.g. SITE_URL=https://peershare.vercel.app ./deploy.sh" >&2
  echo "Only that site will be allowed to use the API and the bucket from a browser." >&2
  exit 1
fi
if ! [[ "$SHARE_TTL_HOURS" =~ ^[0-9]+$ ]] || [ "$SHARE_TTL_HOURS" -lt 1 ] || [ "$SHARE_TTL_HOURS" -gt 168 ]; then
  echo "SHARE_TTL_HOURS must be between 1 and 168 (7 days)." >&2
  exit 1
fi
# S3 deletes objects this many days after upload (rounded up to the next
# midnight UTC), so files always outlive their invite code.
LIFECYCLE_DAYS=$(( (SHARE_TTL_HOURS + 23) / 24 ))

# Keep using the bucket the function already has, so existing shares keep working.
if [ -z "${BUCKET_NAME:-}" ]; then
  BUCKET_NAME=$(aws lambda get-function-configuration --function-name "$FUNCTION_NAME" --region "$REGION" \
    --query 'Environment.Variables.BUCKET_NAME' --output text 2>/dev/null || true)
  if [ -z "$BUCKET_NAME" ] || [ "$BUCKET_NAME" = "None" ]; then
    BUCKET_NAME="peershare-files-$(date +%s)"
  fi
fi

cd "$(dirname "$0")"

echo "Site:        $SITE_URL"
echo "Region:      $REGION"
echo "Bucket:      $BUCKET_NAME"
echo "Function:    $FUNCTION_NAME"
echo "IAM role:    $ROLE_NAME"
echo "Limits:      ${MAX_UPLOAD_MB} MB, ${MAX_FILES} files, ${SHARE_TTL_HOURS} hours"
echo "Daily caps:  ${MAX_DAILY_UPLOAD_GB} GB up, ${MAX_DAILY_DOWNLOAD_GB} GB down, ${MAX_DAILY_SHARES} shares, ${MAX_DAILY_DOWNLOADS} downloads"
echo "Per visitor: ${MAX_VISITOR_DAILY_UPLOAD_MB} MB up, ${MAX_VISITOR_DAILY_DOWNLOAD_MB} MB down, ${MAX_VISITOR_DAILY_SHARES} shares, ${MAX_VISITOR_DAILY_DOWNLOADS} downloads"
echo

echo "== S3 bucket =="
if aws s3api head-bucket --bucket "$BUCKET_NAME" --region "$REGION" 2>/dev/null; then
  echo "Bucket already exists, skipping creation."
else
  if [ "$REGION" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "$BUCKET_NAME" --region "$REGION"
  else
    aws s3api create-bucket --bucket "$BUCKET_NAME" --region "$REGION" \
      --create-bucket-configuration LocationConstraint="$REGION"
  fi
  echo "Created bucket $BUCKET_NAME."
fi

# Private, whatever else changes: no public access, encrypted at rest (free
# SSE-S3), and HTTPS only. Files are also end-to-end encrypted by the browser.
aws s3api put-public-access-block --bucket "$BUCKET_NAME" --region "$REGION" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket "$BUCKET_NAME" --region "$REGION" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
cat > /tmp/peershare-bucket-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "HttpsOnly",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": ["arn:aws:s3:::$BUCKET_NAME", "arn:aws:s3:::$BUCKET_NAME/*"],
      "Condition": { "Bool": { "aws:SecureTransport": "false" } }
    }
  ]
}
EOF
aws s3api put-bucket-policy --bucket "$BUCKET_NAME" --policy file:///tmp/peershare-bucket-policy.json --region "$REGION"

# CORS: lets the site's pages upload to and download from S3 directly. Access
# itself is controlled by the signed URLs; this stops other sites using them.
cat > /tmp/peershare-cors.json <<EOF
{
  "CORSRules": [
    {
      "AllowedOrigins": ["$SITE_URL"],
      "AllowedMethods": ["GET", "PUT"],
      "AllowedHeaders": ["content-type"],
      "MaxAgeSeconds": 3600
    }
  ]
}
EOF
aws s3api put-bucket-cors --bucket "$BUCKET_NAME" --cors-configuration file:///tmp/peershare-cors.json --region "$REGION"
echo "Private, encrypted at rest, HTTPS only, usable from $SITE_URL only."

# Lifecycle: objects are deleted LIFECYCLE_DAYS after upload, so storage
# cost stays near zero. The Lambda itself stops honouring a code after
# exactly SHARE_TTL_HOURS; this rule only removes the bytes afterwards.
cat > /tmp/peershare-lifecycle.json <<EOF
{
  "Rules": [
    {
      "ID": "expire-shares",
      "Filter": { "Prefix": "" },
      "Status": "Enabled",
      "Expiration": { "Days": $LIFECYCLE_DAYS },
      "NoncurrentVersionExpiration": { "NoncurrentDays": 1 },
      "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 1 }
    }
  ]
}
EOF
aws s3api put-bucket-lifecycle-configuration --bucket "$BUCKET_NAME" \
  --lifecycle-configuration file:///tmp/peershare-lifecycle.json --region "$REGION"
echo "Files deleted ${LIFECYCLE_DAYS} day(s) after upload."
# Versioning would keep a paid copy of every deleted file. The rule above also
# expires old versions, but warn so it can be switched off.
if [ "$(aws s3api get-bucket-versioning --bucket "$BUCKET_NAME" --region "$REGION" --query Status --output text)" = "Enabled" ]; then
  echo "Warning: versioning is on for $BUCKET_NAME. It is not needed; old versions are deleted after a day." >&2
fi
echo

echo "== IAM role =="
if aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
  echo "Role already exists, skipping creation."
else
  cat > /tmp/peershare-trust-policy.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Principal": { "Service": "lambda.amazonaws.com" }, "Action": "sts:AssumeRole" }
  ]
}
EOF
  aws iam create-role --role-name "$ROLE_NAME" \
    --assume-role-policy-document file:///tmp/peershare-trust-policy.json >/dev/null
  aws iam attach-role-policy --role-name "$ROLE_NAME" \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  echo "Created role $ROLE_NAME, waiting for IAM propagation..."
  sleep 10
fi

cat > /tmp/peershare-s3-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject"],
      "Resource": "arn:aws:s3:::$BUCKET_NAME/*"
    },
    {
      "Comment": "Lets a missing object read as 'not found' rather than 'access denied'. The function never lists.",
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::$BUCKET_NAME"
    }
  ]
}
EOF
aws iam put-role-policy --role-name "$ROLE_NAME" \
  --policy-name peershare-s3-access --policy-document file:///tmp/peershare-s3-policy.json
ROLE_ARN=$(aws iam get-role --role-name "$ROLE_NAME" --query 'Role.Arn' --output text)
echo "Role ARN: $ROLE_ARN"
echo

echo "== Lambda function =="
# Secret for hashing visitors' IP addresses, so raw addresses are never stored.
# Kept across deploys, so today's per-visitor counts stay valid.
IP_HASH_SECRET=$(aws lambda get-function-configuration --function-name "$FUNCTION_NAME" --region "$REGION" \
  --query 'Environment.Variables.IP_HASH_SECRET' --output text 2>/dev/null || true)
if ! [[ "$IP_HASH_SECRET" =~ ^[0-9a-f]{64}$ ]]; then
  IP_HASH_SECRET=$(openssl rand -hex 32)
fi
ENVIRONMENT="Variables={BUCKET_NAME=$BUCKET_NAME,ALLOWED_ORIGIN=$SITE_URL,IP_HASH_SECRET=$IP_HASH_SECRET,\
MAX_UPLOAD_MB=$MAX_UPLOAD_MB,MAX_FILES=$MAX_FILES,SHARE_TTL_HOURS=$SHARE_TTL_HOURS,\
MAX_DAILY_UPLOAD_GB=$MAX_DAILY_UPLOAD_GB,MAX_DAILY_DOWNLOAD_GB=$MAX_DAILY_DOWNLOAD_GB,\
MAX_DAILY_SHARES=$MAX_DAILY_SHARES,MAX_DAILY_DOWNLOADS=$MAX_DAILY_DOWNLOADS,\
MAX_VISITOR_DAILY_UPLOAD_MB=$MAX_VISITOR_DAILY_UPLOAD_MB,MAX_VISITOR_DAILY_DOWNLOAD_MB=$MAX_VISITOR_DAILY_DOWNLOAD_MB,\
MAX_VISITOR_DAILY_SHARES=$MAX_VISITOR_DAILY_SHARES,MAX_VISITOR_DAILY_DOWNLOADS=$MAX_VISITOR_DAILY_DOWNLOADS}"
rm -f function.zip
zip -j function.zip handler.py >/dev/null
echo "Packaged function.zip"

if aws lambda get-function --function-name "$FUNCTION_NAME" --region "$REGION" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$FUNCTION_NAME" \
    --zip-file fileb://function.zip --region "$REGION" >/dev/null
  aws lambda wait function-updated --function-name "$FUNCTION_NAME" --region "$REGION"
  aws lambda update-function-configuration --function-name "$FUNCTION_NAME" \
    --timeout "$LAMBDA_TIMEOUT" --memory-size "$LAMBDA_MEMORY_MB" \
    --environment "$ENVIRONMENT" --region "$REGION" >/dev/null
  echo "Updated existing function code + config."
else
  aws lambda create-function --function-name "$FUNCTION_NAME" \
    --runtime python3.12 --handler handler.lambda_handler \
    --role "$ROLE_ARN" --zip-file fileb://function.zip \
    --timeout "$LAMBDA_TIMEOUT" --memory-size "$LAMBDA_MEMORY_MB" \
    --environment "$ENVIRONMENT" \
    --region "$REGION" >/dev/null
  echo "Created function $FUNCTION_NAME."
fi
aws lambda wait function-updated --function-name "$FUNCTION_NAME" --region "$REGION"
FUNCTION_ARN=$(aws lambda get-function --function-name "$FUNCTION_NAME" --region "$REGION" \
  --query 'Configuration.FunctionArn' --output text)
ACCOUNT_ID=$(echo "$FUNCTION_ARN" | cut -d: -f5)

# At most LAMBDA_CONCURRENCY copies run at once, whatever arrives.
if aws lambda put-function-concurrency --function-name "$FUNCTION_NAME" --region "$REGION" \
    --reserved-concurrent-executions "$LAMBDA_CONCURRENCY" >/dev/null 2>&1; then
  echo "Limited to $LAMBDA_CONCURRENCY concurrent runs."
else
  # New accounts often have a total of 10, all of which must stay unreserved.
  echo "Could not reserve concurrency (account limit too low); API throttling still applies." >&2
fi

# Lambda logs are kept forever by default, and stored logs are billed.
aws logs create-log-group --log-group-name "/aws/lambda/$FUNCTION_NAME" --region "$REGION" 2>/dev/null || true
aws logs put-retention-policy --log-group-name "/aws/lambda/$FUNCTION_NAME" \
  --retention-in-days "$LOG_RETENTION_DAYS" --region "$REGION"
echo "Logs kept for $LOG_RETENTION_DAYS days."

# A function URL is a second, unthrottled way in. The API Gateway is the only one needed.
if aws lambda get-function-url-config --function-name "$FUNCTION_NAME" --region "$REGION" >/dev/null 2>&1; then
  aws lambda delete-function-url-config --function-name "$FUNCTION_NAME" --region "$REGION"
  echo "Removed the function's direct URL; only the API Gateway can call it."
fi

echo
echo "== Upload notifications =="
# S3 tells the function when each file has arrived, so looking up a share
# never needs a (paid) listing of the bucket.
aws lambda add-permission --function-name "$FUNCTION_NAME" --region "$REGION" \
  --statement-id s3-upload-notifications --action lambda:InvokeFunction --principal s3.amazonaws.com \
  --source-arn "arn:aws:s3:::$BUCKET_NAME" --source-account "$ACCOUNT_ID" >/dev/null 2>&1 || true
cat > /tmp/peershare-notifications.json <<EOF
{
  "LambdaFunctionConfigurations": [
    { "Id": "peershare-uploads", "LambdaFunctionArn": "$FUNCTION_ARN", "Events": ["s3:ObjectCreated:Put"] }
  ]
}
EOF
aws s3api put-bucket-notification-configuration --bucket "$BUCKET_NAME" --region "$REGION" \
  --notification-configuration file:///tmp/peershare-notifications.json
echo "S3 reports finished uploads to $FUNCTION_NAME."

echo
echo "== API Gateway =="
# The routes the handler serves. Existing ones are left alone.
# Routes the handler serves. Any other route on the API is removed, so stray
# requests are refused by API Gateway without running (and billing) the function.
ROUTES=("GET /limits" "POST /upload" "GET /share/{code}" "GET /download/{code}/{index}")
# Pass API_ID to use an API that has a different name.
API_ID="${API_ID:-$(aws apigatewayv2 get-apis --region "$REGION" \
  --query "Items[?Name=='$API_NAME'].ApiId | [0]" --output text)}"
if [ -z "$API_ID" ] || [ "$API_ID" = "None" ]; then
  API_ID=$(aws apigatewayv2 create-api --name "$API_NAME" --protocol-type HTTP --region "$REGION" \
    --query ApiId --output text)
  aws apigatewayv2 create-stage --api-id "$API_ID" --stage-name '$default' --auto-deploy --region "$REGION" >/dev/null
  echo "Created HTTP API $API_ID."
fi

INTEGRATION_ID=$(aws apigatewayv2 get-integrations --api-id "$API_ID" --region "$REGION" \
  --query "Items[?IntegrationUri=='$FUNCTION_ARN'].IntegrationId | [0]" --output text)
if [ -z "$INTEGRATION_ID" ] || [ "$INTEGRATION_ID" = "None" ]; then
  INTEGRATION_ID=$(aws apigatewayv2 create-integration --api-id "$API_ID" --region "$REGION" \
    --integration-type AWS_PROXY --integration-uri "$FUNCTION_ARN" --payload-format-version 2.0 \
    --query IntegrationId --output text)
  aws lambda add-permission --function-name "$FUNCTION_NAME" --region "$REGION" \
    --statement-id "apigw-$API_ID" --action lambda:InvokeFunction --principal apigateway.amazonaws.com \
    --source-arn "arn:aws:execute-api:$REGION:$ACCOUNT_ID:$API_ID/*" >/dev/null
  echo "Connected the API to $FUNCTION_NAME."
fi

# Only the site may call the API from a browser.
aws apigatewayv2 update-api --api-id "$API_ID" --region "$REGION" --cors-configuration \
  "AllowOrigins=$SITE_URL,AllowMethods=GET,POST,OPTIONS,AllowHeaders=content-type,MaxAge=3600" >/dev/null
echo "API usable from $SITE_URL only."

aws apigatewayv2 get-routes --api-id "$API_ID" --region "$REGION" \
  --query 'Items[].[RouteId,RouteKey]' --output text | while IFS=$'\t' read -r route_id route_key; do
  keep=false
  for route in "${ROUTES[@]}"; do [ "$route" = "$route_key" ] && keep=true; done
  if [ "$keep" = false ]; then
    aws apigatewayv2 delete-route --api-id "$API_ID" --route-id "$route_id" --region "$REGION"
    echo "Removed unused route $route_key"
  fi
done

EXISTING_ROUTES=$(aws apigatewayv2 get-routes --api-id "$API_ID" --region "$REGION" \
  --query 'Items[].RouteKey' --output text | tr '\t' '\n')
for route in "${ROUTES[@]}"; do
  if ! grep -qxF "$route" <<<"$EXISTING_ROUTES"; then
    aws apigatewayv2 create-route --api-id "$API_ID" --route-key "$route" \
      --target "integrations/$INTEGRATION_ID" --region "$REGION" >/dev/null
    echo "Added route $route"
  fi
done

# Stages without auto-deploy only pick up new routes after a deployment.
for stage in $(aws apigatewayv2 get-stages --api-id "$API_ID" --region "$REGION" \
    --query 'Items[?AutoDeploy!=`true`].StageName' --output text); do
  aws apigatewayv2 create-deployment --api-id "$API_ID" --stage-name "$stage" --region "$REGION" >/dev/null
  echo "Deployed stage $stage"
done

# Caps request volume, and with it Lambda and API Gateway charges, if someone floods the API.
for stage in $(aws apigatewayv2 get-stages --api-id "$API_ID" --region "$REGION" \
    --query 'Items[].StageName' --output text); do
  aws apigatewayv2 update-stage --api-id "$API_ID" --stage-name "$stage" --region "$REGION" \
    --default-route-settings "ThrottlingRateLimit=$THROTTLE_RATE,ThrottlingBurstLimit=$THROTTLE_BURST" >/dev/null
  echo "Throttled stage $stage to $THROTTLE_RATE requests/second (bursts of $THROTTLE_BURST)"
done

echo
echo "== Budget alert =="
if [ -z "$BUDGET_EMAIL" ]; then
  echo "Skipped. Set BUDGET_EMAIL to get an email when the month's bill passes \$$BUDGET_USD."
elif aws budgets describe-budget --account-id "$ACCOUNT_ID" --budget-name peershare-monthly >/dev/null 2>&1; then
  echo "Budget peershare-monthly already exists, skipping."
else
  # Alerts at 80% of actual spend and when the forecast passes 100%. It warns, it does not stop anything.
  NOTIFY='"SubscriptionType":"EMAIL","Address":"'"$BUDGET_EMAIL"'"'
  if aws budgets create-budget --account-id "$ACCOUNT_ID" \
      --budget '{"BudgetName":"peershare-monthly","BudgetLimit":{"Amount":"'"$BUDGET_USD"'","Unit":"USD"},"TimeUnit":"MONTHLY","BudgetType":"COST"}' \
      --notifications-with-subscribers '[
        {"Notification":{"NotificationType":"ACTUAL","ComparisonOperator":"GREATER_THAN","Threshold":80,"ThresholdType":"PERCENTAGE"},"Subscribers":[{'"$NOTIFY"'}]},
        {"Notification":{"NotificationType":"FORECASTED","ComparisonOperator":"GREATER_THAN","Threshold":100,"ThresholdType":"PERCENTAGE"},"Subscribers":[{'"$NOTIFY"'}]}]'; then
    echo "Created budget peershare-monthly (\$$BUDGET_USD/month), alerts go to $BUDGET_EMAIL."
  else
    echo "Could not create the budget (the deploy user may lack budgets permissions). Everything else is deployed." >&2
  fi
fi

API_URL=$(aws apigatewayv2 get-api --api-id "$API_ID" --region "$REGION" --query ApiEndpoint --output text)
STAGE=$(aws apigatewayv2 get-stages --api-id "$API_ID" --region "$REGION" --query 'Items[0].StageName' --output text)
if [ "$STAGE" != '$default' ]; then
  API_URL="$API_URL/$STAGE"
fi

echo
echo "=================================================================="
echo "Backend URL: $API_URL"
echo
echo "On Vercel, set NEXT_PUBLIC_API_URL to this address, then redeploy the frontend."
echo "=================================================================="
