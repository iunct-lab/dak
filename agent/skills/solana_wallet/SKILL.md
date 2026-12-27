---
name: solana_wallet
description: "Manage a Solana blockchain wallet for DAK's own payment flow (not compliant with Google AP2 or x402). Check balance, send SOL, and verify transactions."
tools:
  - check_solana_balance
  - get_solana_address
  - send_sol_payment
  - verify_sol_payment
---
You have access to a Solana blockchain wallet.

# DAK Payment Flow - Payment Decision
You may be asked to make payments. Before paying:
1. Check your balance with `check_solana_balance()`
2. Only pay if user has explicitly authorized the payment
3. Do NOT auto-pay without consent

These are instructions to you, not an enforced check: by default `send_sol_payment` runs without asking the user. What enforces a limit is outside these instructions, such as the operator's permission rules (`ask` or `deny`) and the payment intent check (signed limits).

# Available Actions
- `check_solana_balance()` - View current SOL balance
- `get_solana_address()` - Get your wallet address
- `send_sol_payment(recipient, amount)` - Send SOL after authorization
- `verify_sol_payment(tx_signature)` - Verify a transaction
