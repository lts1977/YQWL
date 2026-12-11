<img width="1720" height="1187" alt="图片" src="https://github.com/user-attachments/assets/6670940f-d8db-48c7-9516-0b968cf562d9" />
它是什么
一个 Home Assistant 自定义集成「盈趣物联」（domain yingqu，manifest 版本 3.0.0-p17，目标 HA 2026.10.2）。核心设计是单一集成 + 双引擎：LAN 直连为主、云端 MQTT 回退为辅，token 掉线不阻断本地控制。架构见上图，主要模块：

配置层 config_flow.py：密码/短信/免密三种登录 → 选家庭 → 网关发现 → 网格分类 → 设备场景勾选 → reauth
连接层 api.py（云端 REST + HMAC 签名 + token 自愈）、lan_transport.py（TCP 5015 + RSA/AES 握手 + report 长连接）、mqtt.py（下行状态 + 回退上行）、discovery.py
协调层 engine.py（DualEngine 路由）、state_bridge.py（LAN/MQTT 双源状态合并、时间戳取新防竞态）、scene_map.py、storage.py、grid_map.py
10 个实体平台：switch / light / climate / cover / media_player / sensor / binary_sensor / select / scene / event。人体感应做了 event（逐条活动）+ binary_sensor（二态）+ sensor（有人/无人文本）三套，配 60s 保持窗口。
代码整体注释详尽、协议逆向扎实、编译无误，工程质量在本地集成里算上乘。以下是我发现的问题，按轻重排序。
