# IAM templates (history)

The AWS roles these templates described, `truthmachine-ec2-role` and `gha-deploy-oracle`, are
deleted on Mark's go of 2026-12-24 (Daatan/platform#76). They belonged to the Oracul's EC2 box
`i-00ac444b94c5ff9b2`, destroyed on 2026-12-13.

The live Oracul is the GCE VM `oracul`. It reaches AWS through its bridge role
(`docs/ORACLE_DEPLOY.md`), its keys come from Secret Manager `oracul-env`, and its deploy
(`deploy-oracle-gce.yml`) uses no AWS.

The policies, the setup commands and the numbered sections that older comments cite
("infra/iam/README.md §4") are in
[the last version with them](https://github.com/Daatan/retro/blob/1d1c97ca37/infra/iam/README.md).
