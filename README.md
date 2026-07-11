# oura-readiness

Daily exercise-readiness check for an [Oura ring](https://ouraring.com/). Pulls last
night's sleep, today's readiness, recent HR/HRV trends and yesterday's training load,
applies personalised recovery rules, and pushes a one-line verdict
(🟢 GO / 🟡 CAUTION / 🔴 REST) to your phone via [ntfy.sh](https://ntfy.sh).

```
🟢 GO — full intensity OK
📊 Last night vs baseline
• Sleep HR: 52 bpm (base 55, -3) ✓
• HRV: 38 ms (base 36, 107%) ✓
• Sleep score: 91 (base 85) ✓
• Deep sleep: 82 min (base 44) ✓
• Readiness: 92

🏋️ Yesterday: 810 kcal / 156 min — heavy (moderate strain)
  surfing 116min, walking 27min
7-day load: 4465 kcal (~3331 weekly median)
```

## Setup

1. **Oura personal access token** — create one at
   [cloud.ouraring.com/personal-access-tokens](https://cloud.ouraring.com/personal-access-tokens),
   then store it (never commit it):

   ```sh
   printf '%s' 'YOUR_OURA_PAT' > ~/.oura_token
   chmod 600 ~/.oura_token
   ```

2. **ntfy topic** — pick a hard-to-guess topic name, subscribe to it in the
   [ntfy app](https://ntfy.sh/app), then:

   ```sh
   printf '%s' 'your-secret-topic-name' > ~/.ntfy_topic
   chmod 600 ~/.ntfy_topic
   ```

   > Anyone who knows the topic can read your pushes — treat it like a secret.

3. **Install the script** on your `PATH`:

   ```sh
   ln -s "$PWD/oura-readiness.py" ~/.local/bin/oura-readiness.py
   ```

## Usage

```sh
oura-readiness.py            # run + push verdict to ntfy
oura-readiness.py --no-push  # print to stdout only (no notification)
```

## Daily automation (systemd user timer)

The check runs automatically every morning via a systemd **user** timer — no root,
no cloud. Units are in [`systemd/`](systemd/):

```sh
cp systemd/oura-readiness.service systemd/oura-readiness.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now oura-readiness.timer
systemctl --user list-timers oura-readiness.timer   # confirm next run
```

Fires daily at 09:00 local time (`Persistent=true`, so a missed run catches up on wake).

## How it works

- **Recovery** drives the verdict: sleep HR, HRV, sleep score, deep sleep and readiness
  are each compared to a rolling 30-day median baseline. Lower sleep HR and higher HRV
  are better.
- **Training load** can only *worsen* the verdict, never improve it. `day_load()` sets a
  volume tier from active calories / duration, then the workout's Oura intensity label
  adjusts it:
  - A **hard**-labelled session floors at *heavy*.
  - A genuinely tracked **moderate** session (e.g. surfing — which burns 600–1000+ kcal
    yet Oura always labels *moderate*) keeps its volume tier, capped at *heavy*.
  - An unlabelled steady **swim** (Oura can't read in-water HR) caps at *moderate* so its
    inflated high-MET minutes don't read as a hard session.

Requires Python 3 (standard library only — no third-party packages).
