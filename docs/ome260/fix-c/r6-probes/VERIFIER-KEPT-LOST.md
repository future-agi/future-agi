# r6 retention verifier: KEPT/LOST by id (one agent, real Postgres and MinIO, head b8eb8c28)

**207 KEPT, 0 LOST** at `b8eb8c28d`. Every passing case read the copied image from MinIO after cleanup and matched its bytes against the original. The chained-copy cases checked readability after removing the original and again after removing the intermediate copy.

**Evidence:** A = `retention-first.xml` (run A, scratch); B = `retention.xml` (run B, scratch). V10 initially stopped during source-image setup, before copying or deletion, and passed on retry in B. The probe is archived at ``r6-probes/test_probe_r6_retention.py.txt``; the scratch checkout is clean.

**Scenario key:** S = soft-delete 91 days before the sweep; H = permanent ORM delete with immediate cleanup. The second letter is R = row, C = column, D = dataset. SQL = raw SQL row delete followed by sweep. Holder states: L = live, R = restorable (soft-deleted 10 days before the test’s reference time), E = `error` status. For same-dataset row duplicates, deleting the shared column or dataset also deletes the copy itself, so those are not source-only retention scenarios.

| id | scenario | KEPT or LOST | evidence |
|---|---|---|---|
| V1 | Duplicate rows · SR · L | KEPT | A |
| V2 | Duplicate rows · SR · R | KEPT | A |
| V3 | Duplicate rows · SR · E | KEPT | A |
| V4 | Duplicate rows · HR · L | KEPT | A |
| V5 | Duplicate rows · HR · R | KEPT | A |
| V6 | Duplicate rows · HR · E | KEPT | A |
| V7 | Duplicate rows · SQL · L | KEPT | A |
| V8 | Duplicate rows · SQL · R | KEPT | A |
| V9 | Duplicate rows · SQL · E | KEPT | A |
| V10 | Duplicate rows ×2 · SR · L | KEPT | B |
| V11 | Duplicate rows ×2 · SR · R | KEPT | A |
| V12 | Duplicate rows ×2 · SR · E | KEPT | A |
| V13 | Duplicate rows ×2 · HR · L | KEPT | A |
| V14 | Duplicate rows ×2 · HR · R | KEPT | A |
| V15 | Duplicate rows ×2 · HR · E | KEPT | A |
| V16 | Duplicate rows ×2 · SQL · L | KEPT | A |
| V17 | Duplicate rows ×2 · SQL · R | KEPT | A |
| V18 | Duplicate rows ×2 · SQL · E | KEPT | A |
| V19 | Duplicate dataset · SR · L | KEPT | A |
| V20 | Duplicate dataset · SR · R | KEPT | A |
| V21 | Duplicate dataset · SR · E | KEPT | A |
| V22 | Duplicate dataset · SC · L | KEPT | A |
| V23 | Duplicate dataset · SC · R | KEPT | A |
| V24 | Duplicate dataset · SC · E | KEPT | A |
| V25 | Duplicate dataset · SD · L | KEPT | A |
| V26 | Duplicate dataset · SD · R | KEPT | A |
| V27 | Duplicate dataset · SD · E | KEPT | A |
| V28 | Duplicate dataset · HR · L | KEPT | A |
| V29 | Duplicate dataset · HR · R | KEPT | A |
| V30 | Duplicate dataset · HR · E | KEPT | A |
| V31 | Duplicate dataset · HC · L | KEPT | A |
| V32 | Duplicate dataset · HC · R | KEPT | A |
| V33 | Duplicate dataset · HC · E | KEPT | A |
| V34 | Duplicate dataset · HD · L | KEPT | A |
| V35 | Duplicate dataset · HD · R | KEPT | A |
| V36 | Duplicate dataset · HD · E | KEPT | A |
| V37 | Duplicate dataset · SQL · L | KEPT | A |
| V38 | Duplicate dataset · SQL · R | KEPT | A |
| V39 | Duplicate dataset · SQL · E | KEPT | A |
| V40 | Merge · SR · L | KEPT | A |
| V41 | Merge · SR · R | KEPT | A |
| V42 | Merge · SR · E | KEPT | A |
| V43 | Merge · SC · L | KEPT | A |
| V44 | Merge · SC · R | KEPT | A |
| V45 | Merge · SC · E | KEPT | A |
| V46 | Merge · SD · L | KEPT | A |
| V47 | Merge · SD · R | KEPT | A |
| V48 | Merge · SD · E | KEPT | A |
| V49 | Merge · HR · L | KEPT | A |
| V50 | Merge · HR · R | KEPT | A |
| V51 | Merge · HR · E | KEPT | A |
| V52 | Merge · HC · L | KEPT | A |
| V53 | Merge · HC · R | KEPT | A |
| V54 | Merge · HC · E | KEPT | A |
| V55 | Merge · HD · L | KEPT | A |
| V56 | Merge · HD · R | KEPT | A |
| V57 | Merge · HD · E | KEPT | A |
| V58 | Merge · SQL · L | KEPT | A |
| V59 | Merge · SQL · R | KEPT | A |
| V60 | Merge · SQL · E | KEPT | A |
| V61 | Clone · SR · L | KEPT | A |
| V62 | Clone · SR · R | KEPT | A |
| V63 | Clone · SR · E | KEPT | A |
| V64 | Clone · SC · L | KEPT | A |
| V65 | Clone · SC · R | KEPT | A |
| V66 | Clone · SC · E | KEPT | A |
| V67 | Clone · SD · L | KEPT | A |
| V68 | Clone · SD · R | KEPT | A |
| V69 | Clone · SD · E | KEPT | A |
| V70 | Clone · HR · L | KEPT | A |
| V71 | Clone · HR · R | KEPT | A |
| V72 | Clone · HR · E | KEPT | A |
| V73 | Clone · HC · L | KEPT | A |
| V74 | Clone · HC · R | KEPT | A |
| V75 | Clone · HC · E | KEPT | B |
| V76 | Clone · HD · L | KEPT | B |
| V77 | Clone · HD · R | KEPT | B |
| V78 | Clone · HD · E | KEPT | B |
| V79 | Clone · SQL · L | KEPT | B |
| V80 | Clone · SQL · R | KEPT | B |
| V81 | Clone · SQL · E | KEPT | B |
| V82 | Add rows from existing · SR · L | KEPT | B |
| V83 | Add rows from existing · SR · R | KEPT | B |
| V84 | Add rows from existing · SR · E | KEPT | B |
| V85 | Add rows from existing · SC · L | KEPT | B |
| V86 | Add rows from existing · SC · R | KEPT | B |
| V87 | Add rows from existing · SC · E | KEPT | B |
| V88 | Add rows from existing · SD · L | KEPT | B |
| V89 | Add rows from existing · SD · R | KEPT | B |
| V90 | Add rows from existing · SD · E | KEPT | B |
| V91 | Add rows from existing · HR · L | KEPT | B |
| V92 | Add rows from existing · HR · R | KEPT | B |
| V93 | Add rows from existing · HR · E | KEPT | B |
| V94 | Add rows from existing · HC · L | KEPT | B |
| V95 | Add rows from existing · HC · R | KEPT | B |
| V96 | Add rows from existing · HC · E | KEPT | B |
| V97 | Add rows from existing · HD · L | KEPT | B |
| V98 | Add rows from existing · HD · R | KEPT | B |
| V99 | Add rows from existing · HD · E | KEPT | B |
| V100 | Add rows from existing · SQL · L | KEPT | B |
| V101 | Add rows from existing · SQL · R | KEPT | B |
| V102 | Add rows from existing · SQL · E | KEPT | B |
| V103 | ORM value copy · SR · L | KEPT | B |
| V104 | ORM value copy · SR · R | KEPT | B |
| V105 | ORM value copy · SR · E | KEPT | B |
| V106 | ORM value copy · SC · L | KEPT | B |
| V107 | ORM value copy · SC · R | KEPT | B |
| V108 | ORM value copy · SC · E | KEPT | B |
| V109 | ORM value copy · SD · L | KEPT | B |
| V110 | ORM value copy · SD · R | KEPT | B |
| V111 | ORM value copy · SD · E | KEPT | B |
| V112 | ORM value copy · HR · L | KEPT | B |
| V113 | ORM value copy · HR · R | KEPT | B |
| V114 | ORM value copy · HR · E | KEPT | B |
| V115 | ORM value copy · HC · L | KEPT | B |
| V116 | ORM value copy · HC · R | KEPT | B |
| V117 | ORM value copy · HC · E | KEPT | B |
| V118 | ORM value copy · HD · L | KEPT | B |
| V119 | ORM value copy · HD · R | KEPT | B |
| V120 | ORM value copy · HD · E | KEPT | B |
| V121 | ORM value copy · SQL · L | KEPT | B |
| V122 | ORM value copy · SQL · R | KEPT | B |
| V123 | ORM value copy · SQL · E | KEPT | B |
| V124 | Copy of copy · SR · L | KEPT | B |
| V125 | Copy of copy · SR · R | KEPT | B |
| V126 | Copy of copy · SR · E | KEPT | B |
| V127 | Copy of copy · SC · L | KEPT | B |
| V128 | Copy of copy · SC · R | KEPT | B |
| V129 | Copy of copy · SC · E | KEPT | B |
| V130 | Copy of copy · SD · L | KEPT | B |
| V131 | Copy of copy · SD · R | KEPT | B |
| V132 | Copy of copy · SD · E | KEPT | B |
| V133 | Copy of copy · HR · L | KEPT | B |
| V134 | Copy of copy · HR · R | KEPT | B |
| V135 | Copy of copy · HR · E | KEPT | B |
| V136 | Copy of copy · HC · L | KEPT | B |
| V137 | Copy of copy · HC · R | KEPT | B |
| V138 | Copy of copy · HC · E | KEPT | B |
| V139 | Copy of copy · HD · L | KEPT | B |
| V140 | Copy of copy · HD · R | KEPT | B |
| V141 | Copy of copy · HD · E | KEPT | B |
| V142 | Copy of copy · SQL · L | KEPT | B |
| V143 | Copy of copy · SQL · R | KEPT | B |
| V144 | Copy of copy · SQL · E | KEPT | B |
| V145 | Merge then duplicate · SR · L | KEPT | B |
| V146 | Merge then duplicate · SR · R | KEPT | B |
| V147 | Merge then duplicate · SR · E | KEPT | B |
| V148 | Merge then duplicate · SC · L | KEPT | B |
| V149 | Merge then duplicate · SC · R | KEPT | B |
| V150 | Merge then duplicate · SC · E | KEPT | B |
| V151 | Merge then duplicate · SD · L | KEPT | B |
| V152 | Merge then duplicate · SD · R | KEPT | B |
| V153 | Merge then duplicate · SD · E | KEPT | B |
| V154 | Merge then duplicate · HR · L | KEPT | B |
| V155 | Merge then duplicate · HR · R | KEPT | B |
| V156 | Merge then duplicate · HR · E | KEPT | B |
| V157 | Merge then duplicate · HC · L | KEPT | B |
| V158 | Merge then duplicate · HC · R | KEPT | B |
| V159 | Merge then duplicate · HC · E | KEPT | B |
| V160 | Merge then duplicate · HD · L | KEPT | B |
| V161 | Merge then duplicate · HD · R | KEPT | B |
| V162 | Merge then duplicate · HD · E | KEPT | B |
| V163 | Merge then duplicate · SQL · L | KEPT | B |
| V164 | Merge then duplicate · SQL · R | KEPT | B |
| V165 | Merge then duplicate · SQL · E | KEPT | B |
| V166 | Adopt once · SR · L | KEPT | B |
| V167 | Adopt once · SR · R | KEPT | B |
| V168 | Adopt once · SR · E | KEPT | B |
| V169 | Adopt once · SC · L | KEPT | B |
| V170 | Adopt once · SC · R | KEPT | B |
| V171 | Adopt once · SC · E | KEPT | B |
| V172 | Adopt once · SD · L | KEPT | B |
| V173 | Adopt once · SD · R | KEPT | B |
| V174 | Adopt once · SD · E | KEPT | B |
| V175 | Adopt once · HR · L | KEPT | B |
| V176 | Adopt once · HR · R | KEPT | B |
| V177 | Adopt once · HR · E | KEPT | B |
| V178 | Adopt once · HC · L | KEPT | B |
| V179 | Adopt once · HC · R | KEPT | B |
| V180 | Adopt once · HC · E | KEPT | B |
| V181 | Adopt once · HD · L | KEPT | B |
| V182 | Adopt once · HD · R | KEPT | B |
| V183 | Adopt once · HD · E | KEPT | B |
| V184 | Adopt once · SQL · L | KEPT | B |
| V185 | Adopt once · SQL · R | KEPT | B |
| V186 | Adopt once · SQL · E | KEPT | B |
| V187 | Adopt twice · SR · L | KEPT | B |
| V188 | Adopt twice · SR · R | KEPT | B |
| V189 | Adopt twice · SR · E | KEPT | B |
| V190 | Adopt twice · SC · L | KEPT | B |
| V191 | Adopt twice · SC · R | KEPT | B |
| V192 | Adopt twice · SC · E | KEPT | B |
| V193 | Adopt twice · SD · L | KEPT | B |
| V194 | Adopt twice · SD · R | KEPT | B |
| V195 | Adopt twice · SD · E | KEPT | B |
| V196 | Adopt twice · HR · L | KEPT | B |
| V197 | Adopt twice · HR · R | KEPT | B |
| V198 | Adopt twice · HR · E | KEPT | B |
| V199 | Adopt twice · HC · L | KEPT | B |
| V200 | Adopt twice · HC · R | KEPT | B |
| V201 | Adopt twice · HC · E | KEPT | B |
| V202 | Adopt twice · HD · L | KEPT | B |
| V203 | Adopt twice · HD · R | KEPT | B |
| V204 | Adopt twice · HD · E | KEPT | B |
| V205 | Adopt twice · SQL · L | KEPT | B |
| V206 | Adopt twice · SQL · R | KEPT | B |
| V207 | Adopt twice · SQL · E | KEPT | B |
