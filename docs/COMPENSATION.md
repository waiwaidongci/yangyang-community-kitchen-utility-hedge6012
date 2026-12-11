# 补电名册：供电时段外秒数、换班圈、盖章与更正

本模块把“上周有几秒开火落在炉子的供电时段外”换算成补电资格，并在发布补电名册时
替市场办理补电班互换。纯规则在 `service/domain/compensation.py`，持久化与动作在
`service/domain/power_roster.py`。

## 1. 资格口径

- 值班员报来每个摊位用的炉号和测量班号；服务按**那个测量班当时生效的目录版本**
  取该炉的供电时段 `[from_at, until_at)`。
- 落在供电时段外的开火秒数按`炉`去重合并：同一口炉同一秒几锅都开着只算一秒，
  功率为零的行不算，分钟被拆成几行仍按并集计六十秒，只提早半分钟则算三十秒。
- 摊位累计的外秒数达到本期公布的 `threshold_seconds` 就有资格带自己的补电班来换。
- 诊断的 `utility_window` 残量同样按炉合并秒数：一口炉提早一分钟记一笔 60，
  同一分钟被拆成两行仍只记一笔；两块不同的半分钟则各记自己的 30 秒。

`check-compensation-eligibility` 不建立名册，只看一处读数：

```sh
python3 -m service --db state/kitchen.sqlite3 check-compensation-eligibility --json '{
  "stream":"operator-round","threshold_seconds":60,
  "stalls":[{"stall":"jia","furnace":"stove-main","measurement":1}]}'
```

## 2. 换班圈

每个摊位写下一个补电班，并列出愿意换来的班（最想要的在前，自己的班留在最后；
没写的班不接）。两家可以对换，三家以上可以转一圈，每家交出自己的班、接走圈中另一
家的班，每家当期只进一个圈，其余各留原班。

“另约”指公布之后有人另组一圈，圈里每个人比照公布的班都更称心，且各人带的是原来
自己的班。服务按公布安排建一张有向图：`摊位 → 某家` 表示该摊位更想要那家原来
的班；落在有向环上的摊位就是可能另约的摊主，同一人牵涉几个环也只算一人。

`blocking_caps` 给出几档另约人数上限。每一档都给出“最多有几家能调班、各家最后拿
哪个班”；守不住的那档写 `feasible:false`、`status:"impossible"`。

## 3. 发布与盖章

```sh
python3 -m service --db state/kitchen.sqlite3 publish-compensation-roster --input roster.json
```

发布请求里可以带 `blocking_caps`、`corrections`（几份可能的测量更正，各写哪几家
改为哪个班号）以及各摊位对拿到某个班当天雇人的 `savings`。发布结果固定当期安排，
并给出：

- `published.moves/moved/blocking`：当期调班家数与另约人数；
- `arrangement.rings`：每个谈妥的圈及其 `stamp`；
- `savings_today`：当天已经省下的工钱；
- `corrections[].moved`：**每份更正单独试**时，至少有几家合资格摊主能调到班；
- `guaranteed_moved`：各份更正下这一数字的最小值。

圈有两种章，都在得知哪份更正成真前定下：

- **现兑**（`immediate`）：全圈当天即可按新班雇人，往后有人失掉资格也照旧认班，
  工钱当天入账。发布时即生成兑班号。
- **待兑**（`deferred`）：等开班第一家来取时才整圈兑现；期间资格更正还能拆圈重配。

服务替市场在两种目标之间权衡：多省当天工钱、以及更正后让更多合资格摊主调到班。
若同规模、同另约人数的另一种安排（或另一种盖章）能改善其中一项而不损另一项，就
采用改善后的安排。例如甲乙对换后乙可能失去资格、丙丁还能跟甲组圈时，现兑能立刻
省甲的工钱，待兑则把甲原班留给后来三家调换。

## 4. 取班与读回

```sh
python3 -m service --db state/kitchen.sqlite3 redeem-compensation-shift \
  --json '{"roster_id":"r1","stall":"jia","redeemed_at":1796847000}'
python3 -m service --db state/kitchen.sqlite3 inspect-compensation-receipt \
  --json '{"receipt":"rc-..."}'
```

凭兑班号可回读这一圈谁交了哪个班、谁拿到它、盖的章、兑现时所用的名册版本。
重复取班不重复交班；同一圈任一家来取都整圈兑现并返回同一个兑班号。

## 5. 更正

```sh
python3 -m service --db state/kitchen.sqlite3 correct-power-roster \
  --json '{"roster_id":"r1","correction":"late-reading","readings":[{"stall":"yi","measurement":3}]}'
```

晚到的更正与取班并发时：

- 已经兑现的整圈继续占着原先交换的班，其摊位不参加另约；
- 余下还肯换的摊位按新资格重新议，新圈一律待兑；
- 谁也没来取过的待兑圈可以拆开重配；
- 每次更正都生成新的名册版本，旧版本仍可按 `version` 读回。

## 6. 性能

名册发布时一次性算好并冻结当期安排、档位表与更正展望；读名册与取班只读写单行
快照，不重算图或排列。两个值班员并发查询发布处与取班时，每次读到的班和资格都
出自同一版名册。
