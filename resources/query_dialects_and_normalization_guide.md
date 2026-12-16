# 查询规划与语义保真

先把研究对象、方法、结局拆成概念组。组内 OR，组间 AND，排除条件单列。
例式 `("stem cell" OR iPSC) AND editing`，topic_terms 列核心词，明确同义词依据和可能误伤。
本地按归一后的词或连续短语匹配，中文连写要核对断词。主题词用于打分，布尔式决定命中。
年份、语言、研究设计等限制若没有可判字段，应在逐条理由及不确定性里说明，不能虚报已过滤。

| 库 | 请求规划 | 核验重点 |
|---|---|---|
| Crossref | query.bibliographic=stem cell editing | 宽召回后本地复筛，检查 cursor 和 rows |
| EuropePMC | TITLE_ABS:("stem cell" OR iPSC) AND TITLE_ABS:editing | 检查 cursorMark、pageSize |
| PubMed | (iPSC[tiab] OR "stem cell"[tiab]) AND editing[tiab] | 标引滞后，核 retstart |
| OpenAlex | search=stem cell editing | 查看下一游标，倒排摘要按位置重组 |
| Scopus | TITLE-ABS-KEY((iPSC OR "stem cell") AND editing) | 关键词扩大范围，核导出上限 |
| arXiv | (ti:iPSC OR abs:"stem cell") AND all:editing | 版本折叠，记录 start |
| publisher | title 与 abstract 分开 | 网页更新时间不能替代出版日 |
| local_bib_ris | local title OR abstract | 导出可能无摘要 |

每项显式记录原始查询参数、字段差异、同义词、分页终点、限制与协议原句。
遇到 429 只报告留存重试和恢复标记；遇到 401/403 停止并登记授权缺口。
没有提供的响应不能从查询式推断。禁用未经授权补抓。
Crossref 出版字段用 published-print、published-online、issued，入库看 indexed 或 deposited。
EuropePMC 用 pubYear/firstPublicationDate 与 firstIndexDate；OpenAlex 用 publication_year 与 updated_date。
后者只表示库侧时间，不能用作新发表证明。只给年份时不补月日。
