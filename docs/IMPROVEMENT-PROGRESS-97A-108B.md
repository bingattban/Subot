# سجل تنفيذ خطة تحسين Subot — 97A–108B

المرجع الثابت: [الخطة الأصلية الكاملة باللغة الإنجليزية](MASTER-IMPROVEMENT-PLAN-97A-108B.txt).
خط الأساس: [96A / cbe64bd](https://github.com/bingattban/Subot/commit/cbe64bd39ec080edb13c03a7832362194286e1de).
آخر تحديث مسجل: 2026-12-12. هذا سجل أدلة، وليس إعلان قبول للإصدار.

## حالة المراحل

| المرحلة | الهدف وفق الخطة | حالة التنفيذ | المنجز والدليل / المتبقي |
|---|---|---|---|
| 97A | تثبيت خط الأساس وحصر الانحدار | مدمجة | [التقرير](phase97a-baseline.md)، [PR #119](https://github.com/bingattban/Subot/pull/119)، [CI](https://github.com/bingattban/Subot/actions/runs/49013094606): 4/4 ناجحة؛ [فحص main](https://github.com/bingattban/Subot/actions/runs/49014749344) ناجح |
| 97B | تصنيف الفشل والتشخيص | مقبولة برمجياً للمسارات الحالية | الأجزاء [1](phase97b-part1.md)–[8](phase97b-part8.md) و[مصفوفة القبول](phase97b-acceptance-review.md) مدمجة ومختبرة؛ تأهيل النسخة والتزامن 102B والقبول الميداني لاحقاً |
| 98A | العقود المشتركة وسياسة اللغة وواجهة قدرات الترجمة | مقبولة برمجياً (التصميم) | الأجزاء [1](phase98a-part1.md)–[5](phase98a-part5.md) مدمجة ومختبرة؛ لا تفعيل للمسارات الجديدة |
| 98B | حدود الأمان والموارد | قيد الاختبار (الجزء الأول) | [بوابة قبول الشبكة](phase98b-part1.md)؛ الاتصال الفعلي والموارد والتنظيف لاحقاً |
| 99A | تأسيس محلل الوسائط الموحد | لم تبدأ | الحفاظ على المحلل الحالي |
| 99B | محولات الاكتشاف المصرح بها | لم تبدأ | تأهيل كل محول |
| 100A | اكتشاف الترجمات والترتيب حسب اللغة | لم تبدأ | اختبار الترتيب والمسار الوسيط |
| 100B | استخراج الترجمات المضمنة | لم تبدأ | ملفات محلية مؤهلة |
| 101A | الصيغ الإضافية والتحقق الصارم | لم تبدأ | تأهيل صيغة تلو الأخرى |
| 101B | اكتشاف المدة دون تخفيف السياسة | لم تبدأ | الحفاظ على حدود المدة |
| 102A | ربط مسار الرابط بمصادر البحث اختيارياً | لم تبدأ | التفعيل مشروط بـ102B |
| 102B | بوابة الهوية والإصدار والتزامن | لم تبدأ | إثبات المطابقة |
| 103A | موثوقية الحصول على الصوت | لم تبدأ | عدم تغيير بنية ASR |
| 103B | الكاش والذاكرة والاستئناف ودورة حياة الملفات | لم تبدأ | حماية البيانات الحالية |
| 104A | توافق Browser Run | لم تبدأ | عدم التفعيل الضمني |
| 104B | تأهيل المتصفح والتكلفة وعزل الفشل | لم تبدأ | دليل تشغيل فعلي |
| 105A | دمج تسليم العربية لمسار الاسم والسنة | لم تبدأ | المحافظة على استقلال المسار |
| 105B | عزل المسارين وجدولة الموارد المشتركة | لم تبدأ | قياس التزامن والموارد |
| 106A | OCR اختياري | لم تبدأ | يبقى معطلاً حتى التأهيل والموافقة |
| 107A | الانحدار الشامل والتحقق من اللغة والتسليم | لم تبدأ | مصفوفة قبول كاملة |
| 107B | تأهيل الأداء والموارد | لم تبدأ | قياسات قابلة للمقارنة |
| 108A | تجهيز الإصدار وتأهيل الاستضافة المرحلية | لم تبدأ | تحقق فقط، دون نشر إنتاجي |
| 108B | القبول الإنتاجي والتراجع بموافقة المالك | لم تبدأ | نشر واختبار ميداني مشروطان بالموافقة |

## الأدلة المتاحة عند إنشاء السجل

- خط الأساس البرمجي 96A: [CI](https://github.com/bingattban/Subot/actions/runs/48898064959) ناجح في المسارات الأربعة؛ 694 اختبار Python في كل من 3.10 و3.11 و3.12، و12 اختبار Node/Chromium في Core.
- [Trusted publishing](https://github.com/bingattban/Subot/actions/runs/48898065061) ناجح في وضع التحقق فقط.
- بصمة المصدر المرجعية: `86ec224a07a1c8b4c8767c0e5385f028b915df5ecdb0e3b6c6afbafe5be05f32`.
- 97A (2026-12-12): [تقرير المرحلة](phase97a-baseline.md)، رأس PR `3f1a28efd525511a0ca9d99e2b80c7263dd16c9a`، دمج squash `1e235dafa425399a279ed5bd07f32a6ae38b2e2b`. [CI الطلب](https://github.com/bingattban/Subot/actions/runs/49013094606) ناجح في المسارات الأربعة، Core: 694 Python و12 Node/Chromium، صفر فشل أو تجاوز؛ بصمة المصدر مطابقة. لا تغيير في منطق التشغيل. [CI main](https://github.com/bingattban/Subot/actions/runs/49014749344) ناجح في المسارات الأربعة؛ قبول التشغيل الفعلي غير مثبت. دمج توثيق الخطة #120 بعد نجاح [CI المزامنة](https://github.com/bingattban/Subot/actions/runs/49014858802) في `f1981bed9dac429fdea69831795dd617724d4863`؛ [CI main](https://github.com/bingattban/Subot/actions/runs/49015382833) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49015382832) ناجحان بعد التحقق.
- 97B، الجزء الأول (2026-12-12): [PR #121](https://github.com/bingattban/Subot/pull/121) رأس `fc948c9f96a63c4a493e72fe32dbcef5cc8342eb`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49015713023) ناجح في المسارات الأربعة؛ Core 701 Python و12 Node/Chromium دون فشل أو تجاوز. دمج `36eff9081b5ae647c5cb714e2394b6b0e2f3a406`؛ [CI main](https://github.com/bingattban/Subot/actions/runs/49016327723) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49016327661) ناجحان بعد التحقق. فصل الاكتشاف والتنزيل والتسليم دون تغيير مسار العمل.
- 97B، الجزء الثاني (2026-12-12): [PR #122](https://github.com/bingattban/Subot/pull/122)، رأس `82c671c00f61f4b68cd45d62c9a5fe645f78b24b`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49016600517) ناجح في المسارات الأربعة، Core 707 Python و12 Node/Chromium دون فشل أو تجاوز؛ دمج `745091f3b07c69a37038e0192d37f3be4c69bf7d`. [CI main](https://github.com/bingattban/Subot/actions/runs/49017702900) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49017702808) ناجحان بعد التحقق. تشخيص آخر مرحلة وحد المحاولات دون تغيير حدود الموارد.
- 97B، الجزء الثالث (2026-12-12): [PR #123](https://github.com/bingattban/Subot/pull/123)، رأس `4a9567947995324f5ae72bb1cee275a3b9125b65`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49018042853) ناجح في المسارات الأربعة، Core 718 Python و12 Node/Chromium دون فشل أو تجاوز؛ دمج `fa77227e4b2bbdbdf46c705e321a82fd6cd93267`. [CI main](https://github.com/bingattban/Subot/actions/runs/49018877017) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49018877059) ناجحان بعد التحقق. فصل نتائج التحقق والتسليم دون تغيير القواعد.
- 97B، الجزء الرابع (2026-12-12): [PR #124](https://github.com/bingattban/Subot/pull/124)، رأس `d8b635aac97030556e178268ca07d419b0233dec`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49019151983) ناجح في المسارات الأربعة، Core 728 Python و12 Node/Chromium دون فشل أو تجاوز؛ دمج `23e2b3dd25bf8684b4c81fd6aeff4f96c45420be`. [CI main](https://github.com/bingattban/Subot/actions/runs/49020096338) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49020096430) ناجحان بعد التحقق. لا تغيير في أولويات المحركات أو التحقق أو سياسة الوصول.
- 97B، الجزء الخامس (2026-12-12): [PR #125](https://github.com/bingattban/Subot/pull/125)، رأس `05b326dd34ecae3cbe3bcab90c79de531d6dce6b`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49021141454) ناجح في المسارات الأربعة، Core 742 Python و12 Node/Chromium دون فشل أو تجاوز؛ دمج `deb7405e61160715795ed7e21ba77d2705c4e74c`. [CI main](https://github.com/bingattban/Subot/actions/runs/49022117507) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49022117532) ناجحان بعد التحقق. لا تغيير في المحركات أو الاستئناف.
- صيانة CI بطلب المالك: [تقرير قياس الزمن والتحسين](ci-test-speed-optimization.md)، فحص توفر أدوات الوسائط قبل إعادة تثبيتها وإلغاء التشغيل المتجاوز لطلب الدمج نفسه فقط؛ أزيل الكاش الثقيل بعد القياس. لا حذف لاختبار أو تخفيف بوابة. اختبارات الرأس المعدل معلقة؛ لا اعتماد لتحسن الزمن قبل القياس. تبقى 97B غير مكتملة.
- قاعدة دائمة طوال فترة التحسينات: [سياسة متابعة زمن CI والجودة](CI-PERFORMANCE-POLICY.md). نجحت اختبارات #126 الأولى (742 اختبار Python و12 Node/Chromium، المسارات الأربعة)، لكنها استغرقت 234 ثانية مثل #125؛ لا تحسن زمني مثبت. أُعيد مسار 3.10 على الرأس نفسه ونجح (742 اختباراً)، 215 ثانية مثل ما قبل الكاش، واستعادة نحو 4182 MB استغرقت 48 ثانية ضمن setup-python. أزيل الكاش الثقيل وأضيف إلغاء التشغيل المتجاوز فقط داخل طلب الدمج نفسه؛ لا إلغاء لفحوص main أو النشر. نتائج الرأس الجديد معلقة؛ لا اعتماد لنتيجة رأس قديم.
- صيانة CI #126 (2026-12-12): الرأس النهائي `81af9c25ffb3cefaa52c4778bc4b81ab1f8ec715`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49023881120) ناجح 4/4، 742 اختبار Python لكل مسار انحدار و12 Node/Chromium، دون فشل أو تجاوز. دمج `a4f32fc924f44e89130af10b73e26e74dbb3874a`؛ [CI main](https://github.com/bingattban/Subot/actions/runs/49025243314) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49025243274) ناجحان بعد التحقق. زمن التشغيل 383 ثانية مقابل 234 في #125؛ أطول تنفيذ 205 مقابل 229 ثانية وتأخر بدء 3.12 بمقدار 183 ثانية. لا تحسن إجمالي مثبت؛ تستمر سياسة القياس طوال المراحل.
- 97B، الجزء السادس: [PR #127](https://github.com/bingattban/Subot/pull/127)، رأس `982a3b2a5c9fd61dadf898f9220e260b9476bafb`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49025579881) ناجح 4/4، 748 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `dc37b7fcf126d86b98dcff0bce4ca855217233a6`. [CI main](https://github.com/bingattban/Subot/actions/runs/49028081928) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49028081955) ناجحان بعد التحقق. زمن التشغيل 566 ثانية؛ أطول تنفيذ 217 ثانية، وتأخر بدء 3.10 بمقدار 371 ثانية. لم تُحذف اختبارات لتقليل الانتظار.
- 97B، الجزء السابع: [PR #128](https://github.com/bingattban/Subot/pull/128)، رأس `90f462ff80d4fc6065a3d2cc7cdd9c04557c42f4`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49028344330) ناجح 4/4، 756 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `b7332f079c55d002dfc547f54547621e5ea3ffe7`. [CI main](https://github.com/bingattban/Subot/actions/runs/49029615255) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49029615242) ناجحان بعد التحقق. زمن التشغيل 201 ثانية مقابل 566؛ انتظار الأجهزة 4 ثوانٍ، أطول تنفيذ 196 ثانية. لا اختصار للتغطية.
- 97B، الجزء الثامن: [PR #129](https://github.com/bingattban/Subot/pull/129)، رأس `256c16ede454c39df77d44ea0fa9c7a5f70ba051`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49029938945) ناجح 4/4، 765 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `56e7d0597bc0b7464a665e6c948487cc09960500`. [CI main](https://github.com/bingattban/Subot/actions/runs/49117940370) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49117940338) ناجحان بعد التحقق. زمن التشغيل 558 ثانية؛ أطول تنفيذ 222 ثانية وتأخر بدء Core بمقدار 464 ثانية. تستمر الفحوص كاملة.
- 97B، مراجعة القبول: [PR #130](https://github.com/bingattban/Subot/pull/130)، رأس `b79b37afbf5d367cfde8a40f4a897a822f657c77`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49118247646) ناجح 4/4، 767 اختبار Python لكل مسار انحدار و12 Node/Chromium وتأهيل المستخرج الفعلي في المسارات الثلاثة الكاملة. دمج `cbb3eeb2b7421e4de97eb158e779b82625dd9883`؛ [CI main](https://github.com/bingattban/Subot/actions/runs/49120980308) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49120980188) ناجحان بعد التحقق. زمن التشغيل 256 ثانية مقابل 558؛ أطول تنفيذ 197 ثانية. قبول التشخيص البرمجي للمسارات الحالية، دون ادعاء التأهيل الميداني أو مطابقة النسخة والتزامن (102B).
- 98A، الجزء الأول: [PR #131](https://github.com/bingattban/Subot/pull/131)، رأس `2bacfe6a4414d768b5d4fa28fa2bf68d36857d29`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49121320401) ناجح 4/4، 776 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `72ee3160487b6f9e179b1fdc9462ab9538d6a6cf`. [CI main](https://github.com/bingattban/Subot/actions/runs/49122466134) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49122466131) ناجحان بعد التحقق. زمن التشغيل 308 ثوانٍ مقابل 256؛ أطول تنفيذ 201 مقابل 197 ثانية. ترتيب اللغة الجديد غير مفعل.
- 98A، الجزء الثاني: [PR #132](https://github.com/bingattban/Subot/pull/132)، رأس `0fb638192d19847ff15eb6f6a4707e7094a36d38`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49122675514) ناجح 4/4، 787 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `b85c2040c85d471be6734cdc5036a8cc2637f111`. [CI main](https://github.com/bingattban/Subot/actions/runs/49123283010) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49123283030) ناجحان بعد التحقق. زمن التشغيل 205 ثانية مقابل 308، أطول تنفيذ 200 مقابل 201 ثانية. لا تفعيل للعقود في مسارات الإنتاج.
- 98A، الجزء الثالث: [PR #133](https://github.com/bingattban/Subot/pull/133)، رأس `64e70d756a3d818b341930e47fd8cca5626d70e6`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49123527258) ناجح 4/4، 797 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `85d464c129ad6442b658d485835281769b9757e3`. [CI main](https://github.com/bingattban/Subot/actions/runs/49124777563) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49124777564) ناجحان بعد التحقق. زمن التشغيل 225 ثانية مقابل 205؛ أطول تنفيذ 221 ثانية، تثبيت المكتبات 140–162 ثانية. لا تفعيل للسياسة الجديدة.
- 98A، الجزء الرابع: [PR #134](https://github.com/bingattban/Subot/pull/134)، رأس `7d8d8c4a27f9aef2503e15180933c5ce27164212`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49125090487) ناجح 4/4، 809 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `ebe3eb3f44ceab7c616e8990273149ba2fe347de`. [CI main](https://github.com/bingattban/Subot/actions/runs/49126565041) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49126565082) ناجحان بعد التحقق. زمن التشغيل 436 ثانية مقابل 225؛ أطول تنفيذ 256 ثانية (أعلى من وسيط آخر خمسة تشغيلات 27.4%)، انتظار 3.12 بلغ 179 ثانية وتثبيت المكتبات 184 ثانية؛ تم التحقيق ولا اختصار للاختبارات.
- 98A، الجزء الخامس ومراجعة القبول: [PR #135](https://github.com/bingattban/Subot/pull/135)، رأس `ca3e38120ec54ac77ad594940bf597e15dbb9892`؛ [CI](https://github.com/bingattban/Subot/actions/runs/49126851672) ناجح 4/4، 822 اختبار Python لكل مسار انحدار و12 Node/Chromium دون فشل أو تجاوز؛ دمج `0ca4effbf12c13d09d8cc26c0a6228ebc9438843`. [CI main](https://github.com/bingattban/Subot/actions/runs/49127519152) و[التحقق من النشر](https://github.com/bingattban/Subot/actions/runs/49127519150) قيد التنفيذ عند التحديث. زمن التشغيل 249 ثانية مقابل 436 (انخفاض 42.9%)؛ أطول تنفيذ 205 مقابل 256 ثانية. قبول تصميم 98A دون تفعيل أو تأهيل ميداني.
- 98B، الجزء الأول: بوابة نطاقات مصرح بها صراحة، فحص العناوين ونتائج DNS والتحويلات والمراجع المتداخلة، وتأسيس تثبيت الوجهة والتحقق من النظير قبل الطلب، و18 اختباراً جديداً؛ CI معلق. لا اتصال فعلي أو ادعاء بحماية شاملة؛ تبقى طبقة الاتصال الآمن والحدود والتنظيف قبل القبول.
- القبول الميداني السابق لا يزال غير مكتمل: ZeroGPU والفهرسة وPodnapisi وتوافق التشغيل الفعلي واستمرارية التخزين بحاجة إلى دليل. لا بيانات خاصة أو سجلات خام في المستودع.

## قاعدة تحديث السجل بعد كل مرحلة

1. اقرأ الخطة الأصلية والسجل وأحدث main وطلبات الدمج القائمة قبل أي تعديل. لا تعدّل المرجع الأصلي لتبرير اختلاف التنفيذ؛ وثّق الانحراف واطلب موافقة المالك إذا تغير السلوك المعتمد.
2. لكل مرحلة فرع مستقل وطلب دمج؛ حدّث صف المرحلة في نفس طلبها بما تم تنفيذه فعلاً، واربط تقريرها الفني باللغة الإنجليزية. الحالة قبل الاختبارات «قيد الاختبار»، لا «مكتملة».
3. عند الفشل وثّق السبب والإجراء ونتائج الاختبارات الجديدة على الرأس المعدّل؛ لا تعتمد نتيجة رأس قديم. لا تضع مرحلة تابعة على أساس متعثر أو محجوب.
4. بعد الدمج والتحقق من main، سجل معرّف PR وSHA المدمج وروابط CI، وعدد الاختبارات الناجحة والفاشلة والمتجاوزة وأي قيد، في سجل الإنجاز ضمن أول طلب توثيقي/مرحلة لاحقة. ميّز تاريخ التحقق من تاريخ التنفيذ. إذا كانت النتيجة معلقة اكتب PENDING أو NOT RUN، لا تتنبأ بنتيجة.
5. لكل مرحلة سجّل ما حُمي وما تغيّر، الاختبارات الفعلية، الخيارات المفعلة/المعطلة، المخاطر، الرجوع، ومعيار القبول المتبقي وفق القسم 6 من المرجع. لا تستبدل التقرير الإنجليزي بهذا الملخص.
6. حالة التنفيذ: لم تبدأ / قيد التنفيذ / قيد الاختبار / متعثرة / محجوبة / مدمجة. حالة القبول مستقلة: PASS / FAIL / BLOCKED / NOT RUN (أو PENDING قبل توفر النتيجة). الدمج لا يساوي قبولاً ميدانياً. نسبة الإنجاز تحسب من المراحل المستوفية لشروطها، لا من عدد الالتزامات.
7. لا تشغيل نشر فعلي أو تغيير إعدادات الإنتاج دون الموافقة الصريحة وشروط [بوابة الإصدار](release-acceptance.md).

### قالب سجل المرحلة (يُملأ بالأدلة الفعلية)

- Phase / date:
- Prerequisites and gate:
- PR / exact head / merged SHA:
- Changed files and functions / compatibility:
- Tests and commands / exit codes / pass-fail-skip / CI links:
- Flags and route evidence / resource and security impact:
- Known issues / deviations / rollback:
- Main verification / field acceptance / next permitted phase:
