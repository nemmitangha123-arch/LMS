#!/usr/bin/env python3
from database import get_db_connection, close_db_connection

connection = get_db_connection()
try:
    cursor = connection.cursor(dictionary=True)
    
    # Show sample results from results table
    cursor.execute('''
        SELECT 
            student_id, 
            course_id, 
            exam_title, 
            obtained_marks, 
            total_marks,
            ROUND((obtained_marks / total_marks) * 100, 2) AS exam_score_pct
        FROM results 
        LIMIT 10
    ''')
    
    print('=== Sample Results from results table ===')
    results = cursor.fetchall()
    if results:
        for row in results:
            print(f'Student {row["student_id"]}, Course {row["course_id"]}: {row["exam_title"]}, Score: {row["obtained_marks"]}/{row["total_marks"]} = {row["exam_score_pct"]}%')
    else:
        print('No results found')
    
    print()
    
    # Show aggregated exam progress for course 1
    cursor.execute('''
        SELECT 
            student_id,
            course_id,
            COALESCE(SUM(obtained_marks), 0) AS total_obtained,
            COALESCE(SUM(total_marks), 0) AS total_possible,
            COUNT(*) AS exam_count,
            ROUND(COALESCE(SUM(obtained_marks), 0) / NULLIF(COALESCE(SUM(total_marks), 0), 0) * 100, 2) AS exam_percentage
        FROM results 
        WHERE course_id = 1
        GROUP BY student_id, course_id
        LIMIT 10
    ''')
    
    print('=== Exam Progress Calculation (Course 1) ===')
    rows = cursor.fetchall()
    if rows:
        for row in rows:
            if row['total_possible'] > 0:
                print(f'Student {row["student_id"]}: {row["total_obtained"]}/{row["total_possible"]} marks across {row["exam_count"]} exam(s) = {row["exam_percentage"]}%')
            else:
                print(f'Student {row["student_id"]}: No exam results published yet')
    else:
        print('No results for course 1')
        
finally:
    close_db_connection(connection)
