# Kalshi Daily Brief: Setup Guide (no coding needed)

This is a standalone repository. It paper-trades Kalshi (no real money) and emails you one brief a day.
It shares nothing with the Polymarket agent except the same kind of keys, so you can turn either off on its own.

**To pause it:** GitHub -> Actions -> "Daily Kalshi brief" -> the "..." menu -> Disable workflow. (Enable it again the same way.)

## Step 1: Create the repository
1. On github.com click **New repository**, name it e.g. `kalshi-agents`, set it to **Private**, create it.
2. Upload the contents of this zip (the files and folders *inside* the `kalshi-agents` folder, including the
   hidden `.github` folder) with **Add file -> Upload files**. Make sure `.github/workflows/daily.yml` ends up at that exact path,
   and that you don't end up with a second nested `kalshi-agents` folder.

## Step 2: Give GitHub your keys (stored privately)
**Settings -> Secrets and variables -> Actions -> New repository secret.** Add three, with these exact names
(use the same values as in your Polymarket repository):
- `ANTHROPIC_API_KEY`
- `GMAIL_ADDRESS`
- `GMAIL_APP_PASSWORD`

Then **Settings -> Actions -> General -> Workflow permissions -> "Read and write permissions" -> Save.**
(This lets it save its trade history.)

Optional **Variables** tab (same page): `EMAIL_TO` (where the brief goes, defaults to your Gmail),
`USE_BATCH` = `1` (half-price AI, recommended), `SHORTLIST_SIZE`, `KALSHI_EXCLUDE_CATEGORIES` (`none` to include sports).

## Step 3: Check Kalshi's data first (free)
**Actions -> Daily Kalshi brief -> Run workflow -> tick `check_kalshi` -> Run.** It makes no trades and uses no AI.
It emails you a plain report on what Kalshi's data looks like. Send it to Claude.

Then try **Run workflow -> tick `mock`** to see a sample brief with fake data (also free).

## Step 4: Let it run
The daily run happens by itself at about 7:30 AM Pacific (GitHub may delay it). The first real run costs about a
normal day's AI usage; the email footer shows the estimate.

## How it works (same rules as the Polymarket agent)
- Paper bankroll $1,500; bets sized as if the bankroll were $500, capped at about $25 each.
- Three AI researchers estimate the odds; a trade is suggested only if the agreed odds beat the price by 7+ points
  after fees and slippage, and the researchers don't disagree by more than 15 points.
- At most 4 new trades a day, at most half the bankroll in open positions, and a halt if the account falls 25%.
- A market is not researched again for 7 days unless its price moves 8+ points or it enters its last 3 days.
- Sports are excluded; only one market per event is researched; combo bets are skipped.
- Kalshi fees use Kalshi's published formula.

Not financial advice. Paper results do not guarantee real-money results. Before ever using real money,
check that Kalshi is available to you in your state.
