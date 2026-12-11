# HI-Small Exploratory Data Analysis

## Scope and method

Analysis used the cleaned Parquet files with DuckDB limited to 2 GB and two threads; temporary spill files were placed on D:. Pandas and Matplotlib were used only for the small aggregate outputs and chart generation. No model was trained, no feature dataset was created, and no raw or cleaned dataset was modified.

The full-period label-based results below are descriptive only. In particular, they must not be used to select features or thresholds using the eventual test period.

## Canonical account identity

Stored bank IDs remain unchanged strings. The padding is systematic, not occasional: 10,156,690 transaction endpoints have a zero-prefixed bank ID, versus 0 account-file bank IDs. The observed formatting discrepancy includes transaction bank ID `020` resolving to account-file ID `20` (and similarly `011` to `11`, `012` to `12`). For this dataset the helper removes leading ASCII zeroes from digit-only bank IDs (`"000"` becomes `"0"`), and combines that normalized ID with the original account number in an unambiguous length-prefixed key. Account numbers are not normalized.

- Account records: 518,581; unique canonical keys: 518,581.
- Collision groups caused by normalization: 0.
- Sender endpoints resolved: 5,078,345/5,078,345.
- Receiver endpoints resolved: 5,078,345/5,078,345.
- Endpoint raw bank-ID format mismatches resolved canonically: 10,156,690.

The original bank ID and account number remain available in the Parquet files. Identity validation passed without merging distinct account records.

## Class distribution

| Class | Transactions | Share |
|---|---:|---:|
| Normal | 5,073,168 | 99.8981% |
| Laundering | 5,177 | 0.1019% |
| Total | 5,078,345 | 100.0000% |

## Daily activity and chronological windows

| Date | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- |
| 2022-09-01 | 1,114,921 | 322 | 0.0289% |
| 2022-09-02 | 754,449 | 408 | 0.0541% |
| 2022-09-03 | 207,382 | 391 | 0.1885% |
| 2022-09-04 | 207,430 | 407 | 0.1962% |
| 2022-09-05 | 482,650 | 471 | 0.0976% |
| 2022-09-06 | 482,089 | 531 | 0.1101% |
| 2022-09-07 | 482,751 | 497 | 0.1030% |
| 2022-09-08 | 482,773 | 539 | 0.1116% |
| 2022-09-09 | 654,467 | 514 | 0.0785% |
| 2022-09-10 | 208,325 | 442 | 0.2122% |
| 2022-09-11 | 396 | 232 | 58.5859% |
| 2022-09-12 | 281 | 170 | 60.4982% |
| 2022-09-13 | 184 | 106 | 57.6087% |
| 2022-09-14 | 121 | 70 | 57.8512% |
| 2022-09-15 | 46 | 28 | 60.8696% |
| 2022-09-16 | 46 | 26 | 56.5217% |
| 2022-09-17 | 23 | 15 | 65.2174% |
| 2022-09-18 | 11 | 8 | 72.7273% |

### Illustrative chronological windows

The following contiguous date windows (1-7 September train, 8 September validation, 9-10 September test) are an illustrative split based on transaction timestamps, not on label rates. The sparse tail after 2022-09-10 (11-18 September) is kept apart as a "tail stress window" and is not part of the primary benchmark; see the sparse-tail section below.

| Window | Start | End | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- | --- | --- |
| train window | 2022-09-01 | 2022-09-07 | 3,731,672 | 3,027 | 0.0811% |
| validation window | 2022-09-08 | 2022-09-08 | 482,773 | 539 | 0.1116% |
| test window | 2022-09-09 | 2022-09-10 | 862,792 | 956 | 0.1108% |
| tail stress window | 2022-09-11 | 2022-09-18 | 1,108 | 655 | 59.1155% |

### Sparse tail composition

After 2022-09-10, the tail contains 1,108 transactions by payment format: ACH 1,108 (655 positive). Every tail transaction is ACH, so the tail inflates ACH's pooled rate and ACH is the only format observable in that period. ACH's rate on 2022-09-10 and earlier is 0.6383% (3,828/599,689), versus 0.7462% pooled. The tail holds 655 of ACH's 4,483 positives (14.6%).

Payment-format rates restricted to 2022-09-10 and earlier:

| Payment format | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- |
| Cheque | 1,864,331 | 324 | 0.0174% |
| Credit Card | 1,323,324 | 206 | 0.0156% |
| ACH | 599,689 | 3,828 | 0.6383% |
| Cash | 490,891 | 108 | 0.0220% |
| Reinvestment | 481,056 | 0 | 0.0000% |
| Wire | 171,855 | 0 | 0.0000% |
| Bitcoin | 146,091 | 56 | 0.0383% |

## Hour-of-day activity

Counts are pooled across observed dates; hour is the source timestamp's wall-clock hour, with no timezone assumed.

| Hour | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- |
| 0 | 634,726 | 176 | 0.0277% |
| 1 | 193,728 | 152 | 0.0785% |
| 2 | 193,143 | 165 | 0.0854% |
| 3 | 193,249 | 146 | 0.0756% |
| 4 | 193,166 | 154 | 0.0797% |
| 5 | 193,900 | 188 | 0.0970% |
| 6 | 194,456 | 207 | 0.1065% |
| 7 | 193,336 | 195 | 0.1009% |
| 8 | 192,921 | 258 | 0.1337% |
| 9 | 192,952 | 217 | 0.1125% |
| 10 | 193,229 | 234 | 0.1211% |
| 11 | 193,500 | 295 | 0.1525% |
| 12 | 192,972 | 336 | 0.1741% |
| 13 | 192,521 | 292 | 0.1517% |
| 14 | 192,787 | 279 | 0.1447% |
| 15 | 194,871 | 263 | 0.1350% |
| 16 | 193,407 | 311 | 0.1608% |
| 17 | 193,154 | 257 | 0.1331% |
| 18 | 193,321 | 255 | 0.1319% |
| 19 | 192,824 | 231 | 0.1198% |
| 20 | 192,809 | 134 | 0.0695% |
| 21 | 192,192 | 154 | 0.0801% |
| 22 | 191,836 | 128 | 0.0667% |
| 23 | 193,345 | 150 | 0.0776% |

### Hour 0 concentration

Hour 0 holds 634,726 transactions, 3.3x the mean of the other 23 hours (193,201); 18,034 of them are stamped exactly 00:00:00. Only a small share is stamped exactly at midnight, so this is not purely date-only records; the excess is concentrated in particular payment formats (largest in Reinvestment), which suggests batch-style activity early in each day rather than a uniform intraday pattern. The cause is unconfirmed. Hour-0 excess by payment format (expected count is the other-hour mean):

| Payment format | Hour 0 transactions | Mean per other hour | Hour 0 positives |
| --- | --- | --- | --- |
| Reinvestment | 235,962 | 10,656 | 0 |
| Credit Card | 200,179 | 48,832 | 14 |
| Cheque | 103,498 | 76,558 | 18 |
| ACH | 39,071 | 24,423 | 136 |
| Cash | 27,317 | 20,155 | 6 |
| Bitcoin | 18,360 | 5,554 | 2 |
| Wire | 10,339 | 7,022 | 0 |

An hour-of-day feature would therefore partly duplicate payment format. Treat hour 0 as a distinct "batch-like" indicator or exclude hour-of-day from the first feature set; do not read the low hour-0 laundering rate as a night-time effect.

## Payment format

Rates are shown with both transaction and positive counts. Groups below 1,000 transactions are not used for comparative interpretation.

| Payment format | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- |
| Cheque | 1,864,331 | 324 | 0.0174% |
| Credit Card | 1,323,324 | 206 | 0.0156% |
| ACH | 600,797 | 4,483 | 0.7462% |
| Cash | 490,891 | 108 | 0.0220% |
| Reinvestment | 481,056 | 0 | 0.0000% |
| Wire | 171,855 | 0 | 0.0000% |
| Bitcoin | 146,091 | 56 | 0.0383% |

Among groups with at least 1,000 transactions, ACH has the highest observed laundering rate (0.7462%, 4,483/600,797). This is a retrospective description, not a threshold or inference rule.

## Currency-specific amount distributions

Approximate medians are from DuckDB `approx_quantile`. Received and paid amounts are grouped by their matching currencies and class. Currency values must not be pooled or compared as if they shared a unit.

| Side | Currency | Label | Transactions | Min | Approx. median | Mean | Max |
| --- | --- | --- | --- | --- | --- | --- | --- |
| paid | Australian Dollar | 0 | 136,642 | 0.010000 | 1303.994014 | 341942.766978 | 2474350163.850000 |
| paid | Australian Dollar | 1 | 127 | 113.620000 | 5680.780000 | 1414562.536063 | 154264039.640000 |
| paid | Bitcoin | 0 | 146,010 | 0.000001 | 0.069751 | 20.817016 | 135890.107125 |
| paid | Bitcoin | 1 | 56 | 0.003227 | 0.247872 | 0.625377 | 14.333366 |
| paid | Brazil Real | 0 | 70,646 | 0.010000 | 5336.905209 | 4387243.367120 | 149963208139.350000 |
| paid | Brazil Real | 1 | 57 | 10.850000 | 25065.930000 | 42238.228947 | 235748.250000 |
| paid | Canadian Dollar | 0 | 139,914 | 0.010000 | 1142.287720 | 415490.174992 | 5923574187.630000 |
| paid | Canadian Dollar | 1 | 128 | 29.550000 | 7498.725000 | 178334138.726875 | 21500692156.370000 |
| paid | Euro | 0 | 1,166,925 | 0.010000 | 746.592229 | 262356.108548 | 13463989346.240000 |
| paid | Euro | 1 | 1,372 | 0.330000 | 5149.420215 | 925156.442522 | 408736545.670000 |
| paid | Mexican Peso | 0 | 110,067 | 0.010000 | 18813.453086 | 5961755.042449 | 30893133697.470000 |
| paid | Mexican Peso | 1 | 92 | 681.480000 | 127554.845000 | 2691192.565435 | 231712885.490000 |
| paid | Ruble | 0 | 155,045 | 0.010000 | 70117.007232 | 42674617.441589 | 626035501453.450000 |
| paid | Ruble | 1 | 133 | 813.790000 | 356352.705000 | 638684409.683910 | 84853144179.580000 |
| paid | Rupee | 0 | 190,035 | 0.010000 | 65569.576881 | 36514833.935332 | 965933305301.710000 |
| paid | Rupee | 1 | 167 | 152.580000 | 638495.725000 | 412782957.715030 | 66414493570.040000 |
| paid | Saudi Riyal | 0 | 88,640 | 0.010000 | 3454.808196 | 684632.086286 | 3725980237.050000 |
| paid | Saudi Riyal | 1 | 374 | 37.990000 | 31133.168400 | 8139970.113529 | 2597164367.660000 |
| paid | Shekel | 0 | 192,089 | 0.010000 | 3126.820547 | 984756.015691 | 9494645650.850000 |
| paid | Shekel | 1 | 95 | 171.820000 | 10053.100000 | 2305522.960632 | 212840311.410000 |
| paid | Swiss Franc | 0 | 234,667 | 0.010000 | 785.560570 | 311133.843827 | 3576835693.120000 |
| paid | Swiss Franc | 1 | 193 | 14.530000 | 6277.473333 | 14315623.684922 | 2486913147.470000 |
| paid | UK Pound | 0 | 180,606 | 0.010000 | 694.209773 | 251360.717690 | 1397665064.970000 |
| paid | UK Pound | 1 | 132 | 7.800000 | 3395.765000 | 3698951.464545 | 378028185.190000 |
| paid | US Dollar | 0 | 1,893,260 | 0.010000 | 910.151418 | 366886.312180 | 16620608535.740000 |
| paid | US Dollar | 1 | 1,912 | 2.280000 | 5935.885044 | 632000.615549 | 275426029.850000 |
| paid | Yen | 0 | 155,054 | 0.010000 | 95796.331673 | 41056908.853584 | 1046302363293.480000 |
| paid | Yen | 1 | 155 | 3114.090000 | 626132.072500 | 3379896.440194 | 243308041.200000 |
| paid | Yuan | 0 | 213,568 | 0.010000 | 5980.927420 | 1643231.922883 | 5243592783.030000 |
| paid | Yuan | 1 | 184 | 229.820000 | 36582.225000 | 2283537.059891 | 195643766.270000 |
| received | Australian Dollar | 0 | 138,384 | 0.010000 | 1319.735275 | 340685.162884 | 2474350163.850000 |
| received | Australian Dollar | 1 | 127 | 113.620000 | 5680.780000 | 1414562.536063 | 154264039.640000 |
| received | Bitcoin | 0 | 148,095 | 0.000001 | 0.066001 | 20.523980 | 135890.107125 |
| received | Bitcoin | 1 | 56 | 0.003227 | 0.247872 | 0.625377 | 14.333366 |
| received | Brazil Real | 0 | 71,487 | 0.010000 | 5490.300430 | 4711597.939113 | 149963208139.350000 |
| received | Brazil Real | 1 | 57 | 10.850000 | 25065.930000 | 42238.228947 | 235748.250000 |
| received | Canadian Dollar | 0 | 141,229 | 0.010000 | 1145.259838 | 430838.555274 | 5923574187.630000 |
| received | Canadian Dollar | 1 | 128 | 29.550000 | 7498.725000 | 178334138.726875 | 21500692156.370000 |
| received | Euro | 0 | 1,170,645 | 0.010000 | 741.350076 | 257316.663683 | 13463989346.240000 |
| received | Euro | 1 | 1,372 | 0.330000 | 5149.420215 | 925156.442522 | 408736545.670000 |
| received | Mexican Peso | 0 | 110,938 | 0.010000 | 19613.589106 | 6907031.726149 | 30893133697.470000 |
| received | Mexican Peso | 1 | 92 | 681.480000 | 127554.845000 | 2691192.565435 | 231712885.490000 |
| received | Ruble | 0 | 157,228 | 0.010000 | 73363.839849 | 66810957.863408 | 626035501453.450000 |
| received | Ruble | 1 | 133 | 813.790000 | 356352.705000 | 638684409.683910 | 84853144179.580000 |
| received | Rupee | 0 | 191,898 | 0.010000 | 69996.725332 | 47999939.736368 | 965933305301.710000 |
| received | Rupee | 1 | 167 | 152.580000 | 638495.725000 | 412782957.715030 | 66414493570.040000 |
| received | Saudi Riyal | 0 | 89,597 | 0.010000 | 3464.156380 | 680802.749891 | 3725980237.050000 |
| received | Saudi Riyal | 1 | 374 | 37.990000 | 31133.168400 | 8139970.113529 | 2597164367.660000 |
| received | Shekel | 0 | 194,893 | 0.010000 | 3172.456336 | 1063371.558314 | 9494645650.850000 |
| received | Shekel | 1 | 95 | 171.820000 | 10053.100000 | 2305522.960632 | 212840311.410000 |
| received | Swiss Franc | 0 | 237,691 | 0.010000 | 784.975807 | 309921.733329 | 3576835693.120000 |
| received | Swiss Franc | 1 | 193 | 14.530000 | 6277.473333 | 14315623.684922 | 2486913147.470000 |
| received | UK Pound | 0 | 181,123 | 0.010000 | 674.640629 | 249851.894216 | 1397665064.970000 |
| received | UK Pound | 1 | 132 | 7.800000 | 3395.765000 | 3698951.464545 | 378028185.190000 |
| received | US Dollar | 0 | 1,877,429 | 0.010000 | 882.204617 | 313315.997232 | 16620608535.740000 |
| received | US Dollar | 1 | 1,912 | 2.280000 | 5935.885044 | 632000.615549 | 275426029.850000 |
| received | Yen | 0 | 156,164 | 0.010000 | 104555.989529 | 49098312.035707 | 1046302363293.480000 |
| received | Yen | 1 | 155 | 3114.090000 | 626132.072500 | 3379896.440194 | 243308041.200000 |
| received | Yuan | 0 | 206,367 | 0.010000 | 6785.647196 | 1720373.793343 | 5243592783.030000 |
| received | Yuan | 1 | 184 | 229.820000 | 36582.225000 | 2283537.059891 | 195643766.270000 |

Payment format and currency labels are not one-to-one: the Bitcoin payment format and Bitcoin currency overlap only partly (format, paid currency and received currency flags below), so their counts differ by design.

| Format is Bitcoin | Paid in Bitcoin | Received in Bitcoin | Transactions | Positive count |
| --- | --- | --- | --- | --- |
| yes | yes | yes | 146,013 | 56 |
| no | no | yes | 2,138 | 0 |
| yes | no | no | 78 | 0 |
| no | yes | no | 53 | 0 |

Currency category counts and positive counts (rate estimates with fewer than 1,000 observations are not interpreted):

| Side | Currency | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- | --- |
| paid | Australian Dollar | 136,769 | 127 | 0.0929% |
| paid | Bitcoin | 146,066 | 56 | 0.0383% |
| paid | Brazil Real | 70,703 | 57 | 0.0806% |
| paid | Canadian Dollar | 140,042 | 128 | 0.0914% |
| paid | Euro | 1,168,297 | 1,372 | 0.1174% |
| paid | Mexican Peso | 110,159 | 92 | 0.0835% |
| paid | Ruble | 155,178 | 133 | 0.0857% |
| paid | Rupee | 190,202 | 167 | 0.0878% |
| paid | Saudi Riyal | 89,014 | 374 | 0.4202% |
| paid | Shekel | 192,184 | 95 | 0.0494% |
| paid | Swiss Franc | 234,860 | 193 | 0.0822% |
| paid | UK Pound | 180,738 | 132 | 0.0730% |
| paid | US Dollar | 1,895,172 | 1,912 | 0.1009% |
| paid | Yen | 155,209 | 155 | 0.0999% |
| paid | Yuan | 213,752 | 184 | 0.0861% |
| received | Australian Dollar | 138,511 | 127 | 0.0917% |
| received | Bitcoin | 148,151 | 56 | 0.0378% |
| received | Brazil Real | 71,544 | 57 | 0.0797% |
| received | Canadian Dollar | 141,357 | 128 | 0.0906% |
| received | Euro | 1,172,017 | 1,372 | 0.1171% |
| received | Mexican Peso | 111,030 | 92 | 0.0829% |
| received | Ruble | 157,361 | 133 | 0.0845% |
| received | Rupee | 192,065 | 167 | 0.0869% |
| received | Saudi Riyal | 89,971 | 374 | 0.4157% |
| received | Shekel | 194,988 | 95 | 0.0487% |
| received | Swiss Franc | 237,884 | 193 | 0.0811% |
| received | UK Pound | 181,255 | 132 | 0.0728% |
| received | US Dollar | 1,879,341 | 1,912 | 0.1017% |
| received | Yen | 156,319 | 155 | 0.0992% |
| received | Yuan | 206,551 | 184 | 0.0891% |

## Bank and account relationship behavior

“Same bank” compares normalized bank IDs. “Same account” compares canonical account keys. Counts include positives so small groups can be identified.

| Bank relation | Account relation | Transactions | Positive count | Laundering rate |
| --- | --- | --- | --- | --- |
| cross bank | different accounts | 4,387,013 | 5,074 | 0.1157% |
| same bank | different accounts | 100,120 | 92 | 0.0919% |
| same bank | same account | 591,212 | 11 | 0.0019% |

Among groups with at least 1,000 transactions, the highest rate is in the cross bank / different accounts group (0.1157%, 5,074/4,387,013). This label-conditioned full-period result is descriptive.

## Account activity and counterparties

Account activity includes all accounts in the accounts file, including those with no transactions for a role. A counterparty is a distinct other canonical account connected by at least one transaction in either direction; self-links are excluded from counterparty counts.

| Endpoint role | Accounts | Median tx | P90 tx | P99 tx | Maximum tx |
| --- | --- | --- | --- | --- | --- |
| receiver | 518,581 | 2 | 29 | 50 | 1,084 |
| sender | 518,581 | 2 | 28 | 91 | 168,672 |

Across 518,581 accounts, distinct-counterparty quantiles were: median 2, P90 5, P99 13, maximum 14,775. These are full-period retrospective aggregates and are not valid as inference features.

### Highest-frequency senders (descriptive)

| Bank ID | Account | Sent | Received | Counterparties |
| --- | --- | --- | --- | --- |
| 70 | 100428660 | 168,672 | 1,084 | 14,775 |
| 70 | 1004286A8 | 103,018 | 653 | 9,174 |
| 70 | 100428978 | 20,497 | 150 | 1,851 |
| 70 | 1004286F0 | 18,663 | 108 | 1,630 |
| 70 | 100428780 | 17,264 | 117 | 1,482 |
| 70 | 1004289C0 | 16,794 | 132 | 1,500 |
| 70 | 100428810 | 16,426 | 114 | 1,452 |
| 70 | 1004287C8 | 14,174 | 103 | 1,236 |
| 70 | 100428738 | 13,756 | 98 | 1,187 |
| 70 | 100428A51 | 13,073 | 28 | 1,161 |

### Highest-frequency receivers (descriptive)

| Bank ID | Account | Sent | Received | Counterparties |
| --- | --- | --- | --- | --- |
| 70 | 100428660 | 168,672 | 1,084 | 14,775 |
| 70 | 1004286A8 | 103,018 | 653 | 9,174 |
| 40836 | 80F47A310 | 2 | 159 | 79 |
| 70 | 100428978 | 20,497 | 150 | 1,851 |
| 23833 | 8018859B0 | 67 | 144 | 89 |
| 70 | 1004289C0 | 16,794 | 132 | 1,500 |
| 70 | 100428780 | 17,264 | 117 | 1,482 |
| 70 | 100428810 | 16,426 | 114 | 1,452 |
| 4 | 80F0EF460 | 90 | 109 | 4 |
| 70 | 1004286F0 | 18,663 | 108 | 1,630 |

### Most distinct counterparties (descriptive)

| Bank ID | Account | Sent | Received | Counterparties |
| --- | --- | --- | --- | --- |
| 70 | 100428660 | 168,672 | 1,084 | 14,775 |
| 70 | 1004286A8 | 103,018 | 653 | 9,174 |
| 70 | 100428978 | 20,497 | 150 | 1,851 |
| 70 | 1004286F0 | 18,663 | 108 | 1,630 |
| 70 | 1004289C0 | 16,794 | 132 | 1,500 |
| 70 | 100428780 | 17,264 | 117 | 1,482 |
| 70 | 100428810 | 16,426 | 114 | 1,452 |
| 70 | 1004287C8 | 14,174 | 103 | 1,236 |
| 70 | 100428738 | 13,756 | 98 | 1,187 |
| 70 | 100428A51 | 13,073 | 28 | 1,161 |

## Notable aggregate patterns (descriptive)

- ACH contains 4,483/5,177 positives (86.59% of all positives) at an observed rate of 0.7462%.
- After 2022-09-10, only 1,108 transactions remain across 8 days, of which 655 are positive (59.12%); this follows daily rates below 0.22% on the earlier dates. The sharp shift and low tail volume warrant investigation as possible data-construction or coverage artifacts before temporal evaluation.
- The busiest day was 2022-09-01: 1,114,921 transactions, including 322 positives (0.0289%).
- Hour 00 holds 634,726 transactions, far above any other hour, driven mainly by Reinvestment; see the hour-0 section.
- Hour 12:00 had the largest positive count (336 of 192,972 transactions).
- The highest-volume sender account was bank 70, account 100428660, with 168,672 sent transactions.
- The highest-volume receiver account was bank 70, account 100428660, with 1,084 received transactions.
- The account with most distinct counterparties was bank 70, account 100428660, with 14,775.
- These account-level values use all observed transactions, not only history available at a prediction time. They identify candidates for temporal review, not confirmed suspicious behavior or deployable features.

## Candidate ML features

Candidates for later testing on training data only:

- Transaction-local: amount received/paid with their currencies kept separate, payment format, time-of-day/day-of-week features, and bank/account relationship indicators.
- Historical velocity: sender/receiver transaction counts, amounts per currency, and distinct counterparties computed strictly from transactions timestamped before the current transaction, using a defined lookback window and point-in-time account identity.
- Graph/flow signals: prior inbound/outbound counts, unique counterparties, and recency, calculated causally and without future edges.

Do not use `is_laundering`, patterns-file information, same-period/full-period account aggregates, or future-derived information as inference features. `transaction_id` is an identifier, not a predictive feature. Entity names/IDs and bank/account identifiers need a memorization/generalization assessment before inclusion.

## Limitations and suspicious patterns to investigate

- The dataset covers 2022-09-01 through 2022-09-18 only; no timezone is specified.
- The target is highly imbalanced. Rate estimates for small groups are unstable; category counts and positives should accompany rates.
- Currency amounts have different units and heavy ranges; no currency conversion or outlier treatment was applied.
- Exact duplicate rows and same-account transactions are retained. Their domain interpretation is unresolved.
- Account frequency and counterparty counts here use the entire observation period and labels are available for descriptive analysis; these aggregates leak future information if directly used for prediction.
- High transaction activity and high counterparty count are candidates for investigation, not proof of suspiciousness. Review entity behavior and temporally ordered histories before drawing case-level conclusions.

## Split and feature engineering recommendations

1. Primary benchmark range is 2022-09-01 to 2022-09-10: train 2022-09-01–07, validation 2022-09-08, test 2022-09-09–10. Row shares by window (train window 73.5%, validation window 9.5%, test window 17.0%, tail stress window 0.0%) are of all rows.
2. Report the 2022-09-11–18 tail (1,108 transactions) separately as a label-shift stress test, never pooled into the test set or used for model or threshold selection. Do not move records across time to balance class counts.
3. Keep every transaction in a related account/pattern episode on the same side of a split where practical; also report strict forward-in-time performance. The patterns file may be used only to build these evaluation groupings, never as a feature.
4. Use rolling/expanding point-in-time aggregates. For a transaction at time `t`, include only records with event time `< t`; define windows and tie handling explicitly.
5. Fit encoders, thresholds, imputers, feature selection, and any class-handling strategy on training data only. Do not select thresholds from full-period or test-period label results.
6. Evaluate precision-recall behavior and operational alert volumes alongside recall, given the low positive prevalence.

## Generated charts

- `figures/class_imbalance.png`
- `figures/daily_transaction_activity.png`
- `figures/payment_format_laundering_rate.png`
- `figures/hourly_laundering_activity.png`
- `figures/currency_amount_comparisons.png`
- `figures/account_transaction_frequency.png`

Charts are aggregate summaries; currency amount comparisons use separate panels by currency and do not pool values.

## Execution

Analysis and figure generation completed in 51.69 seconds. No model training or dataset writes were performed.
