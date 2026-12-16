import corra

ai = corra.client("intelligence")

answer = ai.ask_insights_agent(message="What were total loan disbursements last month, by branch?")
print(answer.title)
print(answer.sql)
for chart in answer.charts or []:
    print(chart.title, chart.chart_type)

# The narrative and follow-up questions arrive a moment later.
insights = ai.get_waiter("answer_insights_ready").wait(message_id=answer.message_id)
print(insights.insights)
for question in insights.follow_ups:
    print("-", question)
