import asyncio
import time

async def task_a():
    print("  A 开始 (要2秒)")
    await asyncio.sleep(2)
    print("  A 结束")
    return "A的结果"

async def task_b():
    print("  B 开始 (要1秒)")
    await asyncio.sleep(1)
    print("  B 结束")
    return "B的结果"

# ------------------------------------------------
# 写法一：直接 await （串行）
# ------------------------------------------------
async def direct_await():
    print(">>> 直接 await 写法")
    start = time.time()
    
    res_a = await task_a()   # 在这死等2秒，期间没人干活
    res_b = await task_b()   # 等上面彻底完了，再来等这1秒
    
    print(f"结果：{res_a}, {res_b}")
    print(f"总耗时：{time.time() - start:.2f} 秒\n")

# ------------------------------------------------
# 写法二：create_task + await （并发）
# ------------------------------------------------
async def create_then_await():
    print(">>> create_task + await 写法")
    start = time.time()
    
    # 先把两个任务都派出去（同时开始计时）
    t_a = asyncio.create_task(task_a())
    t_b = asyncio.create_task(task_b())
    print("--- 两个任务都已派单，各自在后台跑着 ---")
    
    # 然后老板在这里等着收齐所有结果
    res_a = await t_a
    res_b = await t_b
    
    print(f"结果：{res_a}, {res_b}")
    print(f"总耗时：{time.time() - start:.2f} 秒")

# 运行
asyncio.run(direct_await())
asyncio.run(create_then_await())