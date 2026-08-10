import asyncio
import time

# 1. async def：定义两个可以暂停的协程（菜谱）
async def cook_rice():
    print("[1] 开始淘米、加水，放在电饭锅上")
    # 2. await：等待2秒（模拟煮饭），但此时会交出控制权！
    await asyncio.sleep(1)  
    print("[1] 米饭煮好了！")
    return "热腾腾的米饭"

async def cut_cucumber():
    print("[2] 拿出黄瓜开始切")
    # 2. await：等待1秒（模拟切菜），此时也会交出控制权！
    await asyncio.sleep(1)
    print("[2] 黄瓜切好了！")
    return "凉拌黄瓜"

# 这是老板的总指挥中心（也是一个协程）
async def main():
    # 记录开始时间
    start = time.time()

    # 5. create_task：老板把菜谱做成订单小票（Task），并发出去
    # 注意：此时两个任务都还没真正执行，只是准备好了！
    task1 = asyncio.create_task(cook_rice())
    task2 = asyncio.create_task(cut_cucumber())

    print("--- 老板已经派单，等着收菜 ---")

    # 2. await：老板在这里等待这两个任务全部完成
    # 在等待的过程中，老板会来回切换，让电饭锅煮饭的同时，手也在切黄瓜
    result1 = await task1  
    result2 = await task2  

    # 计算总耗时
    end = time.time()
    print(f"--- 所有菜上齐：{result1}，{result2} ---")
    print(f"总共耗时：{end - start:.2f} 秒")

# 3. Event Loop：这行代码是老板（事件循环）正式启动上班！
if __name__ == "__main__":
    asyncio.run(main())