# Turnkey policies for the owner Polymarket Safe

Deployment-specific, non-secret identifiers:

- service user: `43fe3649-8530-4ecc-a488-3fa67ee8517b`
- owner EOA / signer: `0xc46963dfea191e308eb852bc90a6b97e9cb58db5`
- Polymarket Safe / funder: `0x2c4c6e97b9ca306cc9827d4596b43c3c4905d057`
- chain: Polygon `137`

Create the two permanent signing policies before importing the owner EOA. The
temporary import policy is created last and deleted immediately after a
successful address/binding check. These policies do not allow transaction
signing, exports, transfers, arbitrary raw hashes, or wallet administration.

## Permanent policy 1: standard V2 LP orders

Name: `Allow owner Safe standard LP orders`

Description: `Owner Safe pilot: policy-visible standard V2 orders only, max 25 raw pUSD/shares per side.`

```json
{
  "effect": "EFFECT_ALLOW",
  "consensus": "approvers.any(user, user.id == '43fe3649-8530-4ecc-a488-3fa67ee8517b')",
  "condition": "activity.type == 'ACTIVITY_TYPE_SIGN_RAW_PAYLOAD_V2' && eth.eip_712.primary_type == 'Order' && eth.eip_712.domain.name == 'Polymarket CTF Exchange' && eth.eip_712.domain.version == '2' && eth.eip_712.domain.chain_id == 137 && eth.eip_712.domain.verifying_contract == '0xe111180000d2663c0091e4f400237545b87b996b' && eth.eip_712.message['maker'] == '0x2c4c6e97b9ca306cc9827d4596b43c3c4905d057' && eth.eip_712.message['signer'] == '0xc46963dfea191e308eb852bc90a6b97e9cb58db5' && eth.eip_712.message['signatureType'] == 2 && eth.eip_712.message['makerAmount'] <= 25000000 && eth.eip_712.message['takerAmount'] <= 25000000"
}
```

## Permanent policy 2: neg-risk V2 LP orders

Name: `Allow owner Safe neg-risk LP orders`

Description: `Owner Safe pilot: policy-visible neg-risk V2 orders only, max 25 raw pUSD/shares per side.`

```json
{
  "effect": "EFFECT_ALLOW",
  "consensus": "approvers.any(user, user.id == '43fe3649-8530-4ecc-a488-3fa67ee8517b')",
  "condition": "activity.type == 'ACTIVITY_TYPE_SIGN_RAW_PAYLOAD_V2' && eth.eip_712.primary_type == 'Order' && eth.eip_712.domain.name == 'Polymarket CTF Exchange' && eth.eip_712.domain.version == '2' && eth.eip_712.domain.chain_id == 137 && eth.eip_712.domain.verifying_contract == '0xe2222d279d744050d28e00520010520000310f59' && eth.eip_712.message['maker'] == '0x2c4c6e97b9ca306cc9827d4596b43c3c4905d057' && eth.eip_712.message['signer'] == '0xc46963dfea191e308eb852bc90a6b97e9cb58db5' && eth.eip_712.message['signatureType'] == 2 && eth.eip_712.message['makerAmount'] <= 25000000 && eth.eip_712.message['takerAmount'] <= 25000000"
}
```

## Temporary policy 3: secure owner-key import

Name: `Temporary main EOA import`

Description: `Delete immediately after the expected EOA is imported and verified against the 1/1 Safe.`

```json
{
  "effect": "EFFECT_ALLOW",
  "consensus": "approvers.any(user, user.id == '43fe3649-8530-4ecc-a488-3fa67ee8517b')",
  "condition": "activity.type == 'ACTIVITY_TYPE_INIT_IMPORT_PRIVATE_KEY' || activity.type == 'ACTIVITY_TYPE_IMPORT_PRIVATE_KEY'"
}
```

## Required order

1. Create both permanent policies.
2. Create the temporary import policy.
3. Configure the loopback onboarding service with `EXPECTED_WALLET_KIND=safe`,
   the exact owner EOA, and the exact Safe funder.
4. Import only through the Turnkey iframe. Never paste the key into Telegram,
   SSH, shell history, or a server environment file.
5. Verify the imported Ethereum address and on-chain Safe owner/threshold.
6. Delete the temporary import policy.
7. Save the resulting Turnkey private-key ID in the root-owned Helsinki env.
8. Derive fresh CLOB L2 credentials for this signer and perform authenticated
   read-only balance/open-order checks before any live confirmation exists.
